"""


This is a vital component of the Ratio1 ecosystem (Ratio1 Edge Protocol). It is a network monitor plugin
that is responsible for monitoring the network status of the nodes in the network as well as persisting
the network status to the database and triggering the epoch serialization


"""
from naeural_core.business.base import BasePluginExecutor
from naeural_core.business.mixins_admin.network_monitor_mixin import _NetworkMonitorMixin, NMonConst
from naeural_core.constants import NET_MON_01_SUPERVISOR_LOG_TIME
# Runs the periodic network-status save on its own thread instead of on this plugin's thread.
from naeural_core.main.serialization_manager import SerializationManager

__VER__ = '1.0.1'

_CONFIG = {
  **BasePluginExecutor.CONFIG,

  'ALLOW_EMPTY_INPUTS'            : True,
  
  "PROCESS_DELAY"                 : 10,
  
  "SUPERVISOR"                    : False, # obsolete as of 2025-02-03
  "SUPERVISOR_ALERT_TIME"         : 30,
  "SUPERVISOR_LOG_TIME"           : NET_MON_01_SUPERVISOR_LOG_TIME,
  "SEND_IF_NOT_SUPERVISOR"        : False,
  
  "ALERT_RAISE_CONFIRMATION_TIME" : 1,
  "ALERT_LOWER_CONFIRMATION_TIME" : 2,
  "ALERT_DATA_COUNT"              : 2,
  "ALERT_RAISE_VALUE"             : 0.75,
  "ALERT_LOWER_VALUE"             : 0.4,
  "ALERT_MODE"                    : 'mean',
  "ALERT_MODE_LOWER"              : 'max',
  
  "DEBUG_EPOCHS"                  : False,
  
  
  # debug stuff
  "LOG_INFO"            : False,
  "LOG_FULL_INFO"       : False,
  "EXCLUDE_SELF"        : False,
  "SAVE_STATUS_SNAPSHOT": False,
  "STATUS_SNAPSHOT_FILE": "netmon_status.json",
  #
  # Seconds between two saves of the network status on an oracle (the heartbeat history and the epochs
  # status, about 20 MB). A setting of its own: it was SAVE_NMON_EACH (12) iterations of PROCESS_DELAY, so
  # 120 s with the default PROCESS_DELAY of 10. One save costs an oracle with 0.7 CPU core 1.5-1.9 s when
  # idle and 6.1-6.3 s when busy, so 600 s means five times fewer of them. The status is also saved once
  # more at a clean stop, starting as the first step of the close, so the longer interval costs data only
  # when the node crashes or is killed before that save is written: then up to 10 minutes of recorded
  # heartbeats, plus the time of one save.
  "SAVE_NMON_SECONDS"   : 600,

  'VALIDATION_RULES': {
    **BasePluginExecutor.CONFIG['VALIDATION_RULES'],
  },
}


class NetMon01Plugin(
  BasePluginExecutor,
  _NetworkMonitorMixin,
  ):
  CONFIG = _CONFIG

  def __init__(self, **kwargs):
    super(NetMon01Plugin, self).__init__(**kwargs)
    self.__supervisor_log_time = 0
    self.__state_loaded = False
    self.__last_epoch_debug_time = 0
    return

  def startup(self):
    super().startup()
    return

  def _is_truthy_env_value(self, value, default=False):
    """
    Normalize NETMON environment toggles to a boolean value.

    Parameters
    ----------
    value : object
      Raw environment value read from ``os.environ``.
    default : bool, optional
      Value returned when the environment variable is unset.

    Returns
    -------
    bool
      ``True`` only for the accepted truthy textual values used by the admin
      plugins. Unset values fall back to ``default``.
    """
    if value is None:
      return default
    return str(value).lower() in ['true', '1', 'yes']
  
  def on_init(self):
    """
    Settle the supervisor flag, read the sending options from the environment and start the periodic save.

    The supervisor flag of the configuration is aligned with the node's real role. The options that
    control how the current network is sent (only online nodes, index by address, sending period,
    compression) are read from the environment. Last, the periodic save of the network status is
    registered with the SerializationManager, which runs it on a thread kept for this save alone, so this
    plugin's thread no longer runs the save. The cadence it was registered with is logged.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Raises
    ------
    ValueError
      From ``SerializationManager.register`` when ``SAVE_NMON_SECONDS`` is not a positive, finite number on
      an oracle: the plugin does not start.

    Notes
    -----
    An oracle saves the heartbeat history and the epochs status every ``SAVE_NMON_SECONDS`` (600 s); any
    other node saves only its epochs status, every 300 s. Both are seconds of their own and no longer a
    number of plugin iterations: before, an oracle saved every ``SAVE_NMON_EACH`` (12, at most 20)
    iterations and any other node every 30, one iteration being ``PROCESS_DELAY`` seconds, so every 120 s
    and 300 s with the default ``PROCESS_DELAY`` of 10. ``SAVE_NMON_EACH`` is no longer read. The save is
    registered with ``at_stop``: it runs once more at a clean stop, starting as the first step of the close
    and written while the rest of the node closes (before, nothing was saved at stop and a restart lost what
    was recorded since the last periodic save). The interval is read once, here: a later change of
    ``SAVE_NMON_SECONDS`` applies when the plugin starts again.

    Examples
    --------
    >>> plugin.on_init()   # an oracle: its status is saved every 600 s and once at a clean stop
    """
    # the following code was left here for historical reasons only
    # convert supervisor to bool if needed
    is_supervisor = self.cfg_supervisor
    if isinstance(is_supervisor, str):
      self.P("Found string value for SUPERVISOR: {}. Converting to bool".format(is_supervisor))
      self.config_data['SUPERVISOR'] = is_supervisor.lower() == 'true'
    #endif is string
    
    if self.is_supervisor_node != self.cfg_supervisor:
      self.P("Warning: Detected admin pipeline config SUPERVISOR={} on node with is_supervisor_node={}".format(
        self.cfg_supervisor, self.is_supervisor_node), color='r'
      )
      self.config_data['SUPERVISOR'] = self.is_supervisor_node
      self.P("Running with SUPERVISOR={}".format(self.cfg_supervisor))
    
    
    # NOTE: SET THE ENVIRONMENT VARIABLES in Dockerfile for Ratio1 implementations
    
    # variable to check if only online nodes should be sent in CURRENT_NETWORK
    
    _send_only_online = self.os_environ.get(self.const.EE_NETMON_SEND_ONLY_ONLINE_ENV_KEY, False)
    self.__send_only_online = str(_send_only_online).lower() in ['true', '1', 'yes']
    
    # index CURRENT_NETWORK by address or by eeid
    _address_as_index = self.os_environ.get(self.const.EE_NETMON_ADDRESS_INDEX_ENV_KEY, False)
    self.__address_as_index = str(_address_as_index).lower() in ['true', '1', 'yes']
    
    # send current network each random seconds (0 means no random delay and execute each send 
    # of CURRENT_NETWORK at each PROCESS_DELAY)
    # R1: EE_NETMON_SEND_CURRENT_NETWORK_EACH  = 50-70
    # other: 0
    try:
      _send_current_network_each = int(self.os_environ.get(
        self.const.EE_NETMON_SEND_CURRENT_NETWORK_EACH_ENV_KEY, 0
      ))
      _send_current_network_each = (
        _send_current_network_each // 2 + self.np.random.randint(1, _send_current_network_each // 2)
      )
    except:
      _send_current_network_each = 0
    self.__send_current_network_each = _send_current_network_each
    _compress_netmon = self.os_environ.get(self.const.EE_NETMON_COMPRESS_ENV_KEY, None)
    self.__compress_netmon = self._is_truthy_env_value(_compress_netmon, default=self.const.ETH_ENABLED)
    self.__last_current_network_time = 0
    msg = f'Netmon initialised:'
    msg += f'\n  - {self.send_current_network_each=}'
    msg += f'\n  - {self.send_only_online=}'
    msg += f'\n  - {self.compress_netmon=}'
    msg += f'\n  - {self.cfg_supervisor=}'
    msg += f'\n  - {self.is_supervisor_node=}'
    msg += f'\n  - {self.cfg_supervisor_log_time=}'
    self.P(msg)
    # What is saved, as before: an oracle saves the heartbeat history and the epochs status, any other node
    # only its epochs status.
    save = self.netmon.network_save_status if self.cfg_supervisor else self.netmon.epoch_manager.save_status
    # Seconds between two saves, no longer a number of iterations of PROCESS_DELAY seconds: SAVE_NMON_SECONDS
    # (600 s) on an oracle, where it was 12 iterations, 120 s with the default PROCESS_DELAY of 10, for a
    # 20 MB save; 300 s on any other node, which saves only its small epochs status (it was 30 iterations,
    # the same 300 s with that default). A value that is not a positive number is refused by the
    # SerializationManager and the plugin does not start. It is read here, once: a later change applies
    # when the plugin starts again.
    every = self.cfg_save_nmon_seconds if self.cfg_supervisor else 300
    # The SerializationManager runs the save on a thread kept for this save alone. On this thread one save
    # stopped this plugin's iteration (history, rankings, the current-network payload) for 1.5-1.9 s on an
    # idle node and 6.1-6.3 s on a busy one (20 MB, 0.7 CPU); now the iteration does not wait for it.
    # at_stop: one more save at a clean stop. It starts as the first step of the close and is written while
    # the rest of the node closes, so a restart loses only the few seconds recorded after it. A stop from the
    # host keeps it when the container's stop timeout leaves room for this one save, not for the whole close.
    # Before, nothing was saved at stop and every restart lost up to one interval, which would now be up to
    # 600 s on an oracle.
    SerializationManager.instance.register(save, every=every, at_stop=True)
    self.P("Netmon status save registered every {}s and at a clean stop".format(every))
    return
  
  @property
  def address_as_index(self):
    return self.__address_as_index
  
  @property
  def send_only_online(self):
    return self.__send_only_online
  
  @property 
  def send_current_network_each(self):
    return self.__send_current_network_each

  @property
  def compress_netmon(self):
    return self.__compress_netmon

  def _maybe_prepare_netmon_payload(self, payload):
    """
    Wrap payload serialization so NET_MON compression happens at ``to_dict`` time.

    Parameters
    ----------
    payload : GeneralPayload or None
      Freshly-created NET_MON payload object returned by ``_create_payload``.

    Returns
    -------
    GeneralPayload or None
      The same payload instance when compression is disabled, or the same
      instance with ``to_dict`` replaced by a cached encoder that emits NETMON
      v2 wire dictionaries.

    Notes
    -----
    The wrapper preserves the normal payload creation path and applies the
    compression boundary only after the payload has been materialized through
    ``to_dict``. The encoded dictionary is cached so repeated serialization in
    the same send cycle does not recompress the business body.
    """
    if payload is None or not self.compress_netmon:
      return payload

    original_to_dict = payload.to_dict
    payload_dict = original_to_dict()
    encoded_payload = self.const.PAYLOAD_DATA.maybe_encode_netmon_payload(
      payload_dict,
      log=self.log,
    )

    def compressed_to_dict():
      return self.deepcopy(encoded_payload)

    payload.to_dict = compressed_to_dict
    return payload
  

  def _maybe_load_state(self):
    """
    This is partially redundant due to the fact that netmon already loads state
    in its bootup. However, this is a safety measure to ensure that the state is loaded.
    """
    if self.netmon.state_already_loaded:
      return
    self.netmon.network_load_status()
    return
  
  def on_command(self, data, **kwargs):

    request_type = 'history' #default to history
    target_node = None
    target_addr = None
    request_type = 'history'
    request_options = {}
    if isinstance(data, dict):
      dct_cmd = {k.lower() : v for k,v in data.items()} # lower case instance command keys
      target_node = dct_cmd.get('node', None)
      target_addr = dct_cmd.get('addr', None)
      request_type = dct_cmd.get('request', 'history')
      request_options = dct_cmd.get('options', {})

    if target_node is not None:
      target_addr = target_addr or self.netmon.network_node_addr(target_node)

    if target_addr is not None:
      self.P("Network monitor on {} ({}) received request for {} ({}): {}".format(
        self.e2_addr, self.eeid, target_addr, target_node, data))
      self._exec_netmon_request(
        target_addr=target_addr,
        request_type=request_type,
        request_options=request_options,
        data=data,
      )
    else:
      self.P("Network monitor on {} ({}) received invalid request for {} ({}): {}".format(
        self.e2_addr, self.eeid, target_addr, target_node, data), color='r')
    return
  
  def _maybe_save_debug_epoch(self):
    if self.cfg_debug_epochs and self.time() - self.__last_epoch_debug_time > 3600: # 1 hour
      self.__last_epoch_debug_time = self.time()
      epoch_manager = self.netmon.epoch_manager
      epoch_node_list = epoch_manager.get_node_list()
      epoch_node_states = [epoch_manager.get_full_node_state(node) for node in epoch_node_list]
      epoch_node_states = self.deepcopy(epoch_node_states)
      for entry in epoch_node_states:
        entry['current_epoch']['hb_dates'] = sorted(entry['current_epoch']['hb_dates'])
      epoch_node_epochs = [epoch_manager.get_node_epochs(node) for node in epoch_node_list]
      epoch_node_previous_epoch = [epoch_manager.get_node_previous_epoch(node) for node in epoch_node_list]
      epoch_node_last_epoch = [epoch_manager.get_node_last_epoch(node) for node in epoch_node_list]
      epoch_node_first_epoch = [epoch_manager.get_node_first_epoch(node) for node in epoch_node_list]
      epoch_stats = epoch_manager.get_stats()
      debug_epoch={
        "node_list": epoch_node_list,
        "node_states": epoch_node_states,
        "node_epochs": epoch_node_epochs,
        "node_previous_epoch": epoch_node_previous_epoch,
        "node_last_epoch": epoch_node_last_epoch,
        "node_first_epoch": epoch_node_first_epoch,
        "stats": epoch_stats,
      }
      self.log.save_output_json(
        data_json=debug_epoch,
        fname="{}.json".format(self.now_str(short=True)),
        subfolder_path="debug_epoch",
        indent=True,
      )
    return

  def _maybe_save_status_snapshot(self, current_nodes):
    """
    Persist a read-only diagnostic view of ``network_nodes_status`` when asked.

    The option is disabled by default. It is primarily used by isolated
    communication testbeds where an external command needs to inspect NetMon's
    in-process view without issuing mutating commands to the node.
    """
    if not self.cfg_save_status_snapshot:
      return
    if not isinstance(current_nodes, dict):
      return
    self.log.save_json_to_data(
      dct=current_nodes,
      fname=self.cfg_status_snapshot_file,
      indent=True,
    )
    return

  
  def process_whitelists(self, current_network):
    """
    this function constructs a full whitelist from all nodes in the current network then
    replaces the individual whitelists with indexes to the full whitelist
    the full whitelist is sorted so that indexes are consistent across nodes
    """
    dct_whitelist = {}
    if self.const.ETH_ENABLED:
      full_whitelist = set()
      for addr in current_network:
        whitelist = current_network[addr].get(self.const.PAYLOAD_DATA.NETMON_WHITELIST, [])
        full_whitelist.update(whitelist)
      lst_whitelist = sorted(list(full_whitelist))
      dct_whitelist = {addr:idx for idx,addr in enumerate(lst_whitelist)}
      for addr in current_network:
        whitelist = current_network[addr].get(self.const.PAYLOAD_DATA.NETMON_WHITELIST, [])
        idxs = [dct_whitelist[w] for w in whitelist if w in dct_whitelist]
        current_network[addr][self.const.PAYLOAD_DATA.NETMON_WHITELIST] = idxs
    return current_network, dct_whitelist
  

  def _process(self):
    """
    Run one monitoring iteration and, when it is time, build the current-network payload.

    Each iteration refreshes the epoch manager's cached data, updates the node history and the rankings
    and, on an oracle, calculates the epoch statistics, checks for lost nodes and periodically logs the
    network. When the sending period has passed (on an oracle, or on any node configured to send), it
    builds the payload that carries the current network.

    Returns
    -------
    GeneralPayload or None
      The current-network payload when one is due in this iteration, otherwise None.

    Notes
    -----
    The periodic save of the network status is not made here: ``on_init`` registered it with the
    SerializationManager, which runs it on a thread kept for this save alone, every ``SAVE_NMON_SECONDS``
    on an oracle (300 s on any other node) and once more at the start of a clean stop's close. One save used to
    stop this thread for 1.5-1.9 s on an idle node and 6.1-6.3 s on a busy one (20 MB at 0.7 CPU).

    Examples
    --------
    >>> payload = self._process()   # the plugin's loop, at each iteration
    >>> payload is None             # the sending period has not passed, or this node does not send
    True
    """
    payload = None
    self.netmon.epoch_manager.maybe_update_cached_data()
    self._maybe_load_state()
    
    # TODO: change to addresses later
    current_nodes, new_nodes = self._add_to_history()       
    self._maybe_save_status_snapshot(current_nodes)
    ranking = self._get_rankings()    
    
    str_ranking = ", ".join(["{}:{:.0f}:{:.1f}s".format(a,b,c) for a,b,c in ranking])
    
    
    is_anomaly, alerted_nodes = False, None
    
    current_network = None
    current_alerted = None
    is_supervisor = False
    current_ranking = ranking
    current_new = new_nodes
    # The periodic save of the network status is no longer made here: on_init registered it with the
    # SerializationManager, which runs it on a thread kept for this save alone (see on_init for the interval).
    if self.cfg_supervisor:
      self.netmon.epoch_manager._maybe_calculate_stats()

      is_anomaly, alerted_nodes = self._supervisor_check()
      self.alerter_add_observation(int(is_anomaly))        
      current_network = current_nodes
      current_alerted = alerted_nodes
      is_supervisor = True  

      configured_supervisor_log_time = self.cfg_supervisor_log_time
      elapsed = self.time() - self.__supervisor_log_time
      if configured_supervisor_log_time is not None and elapsed > configured_supervisor_log_time:
        str_log = "***** Supervisor node sending status for network of {} nodes *****".format(len(current_network))
        known_nodes = self.netmon.network_known_nodes()
        for addr in known_nodes:
          try:
            eeid = self.netmon.network_node_eeid(addr) or addr
          except Exception:
            eeid = addr  # A failed alias lookup cannot interrupt this diagnostic or summary publication.
          str_eeid = "'{}'".format(eeid[:10])
          str_eeid = "{:<13}".format(str_eeid)
          node_info = known_nodes[addr]
          _key = addr if self.address_as_index else eeid
          working_status = current_network.get(_key, {}).get(
            self.const.PAYLOAD_DATA.NETMON_STATUS_KEY, False
          )
          pipelines = node_info['pipelines']
          last_received = node_info['timestamp']
          ago = "{:5.1f}".format(round(self.time() - last_received, 2))
          ago = ago.strip()[:5]
          str_log += "\n - Node: <{}> {} ago {}s had {} pipelines, status: {}".format(
            addr, str_eeid, ago, len(pipelines), working_status
          )
        nr_dir, nr_hb = self.netmon.get_hb_vs_direct_pipeline_sources()
        str_log +=   "\n   Sources: {} direct, {} hb".format(nr_dir, nr_hb)
        self.P(str_log)
        self.__supervisor_log_time = self.time()
      #endif supervisor log time       
    #endif supervisor or not
    
    self._maybe_save_debug_epoch()

    should_send = (self.time() - self.__last_current_network_time) > self.send_current_network_each
    if (self.cfg_supervisor or self.cfg_send_if_not_supervisor) and should_send:
      if self.send_only_online:
        # we only send online nodes or nodes are allowed by this node (thus might be oracles)
        current_network = {
          k : v for k,v in current_network.items() 
          if (
            v.get(self.const.PAYLOAD_DATA.NETMON_STATUS_KEY, "") == self.const.PAYLOAD_DATA.NETMON_STATUS_ONLINE 
            or
            self.bc.is_node_allowed(v.get(self.const.PAYLOAD_DATA.NETMON_ADDRESS))
          )
        }    
      message="" if len(current_alerted) == 0 else "Missing/lost processing nodes: {}".format(list(current_alerted.keys()))
      # compress whitelists if needed  
      n_nodes = len(current_network)
      netsize = len(self.json_dumps(current_network))
      if self.const.ETH_ENABLED:
        # this is a EVM-based implementation so we need to process whitelists
        current_network, dct_whitelist = self.process_whitelists(current_network)
        n_nodes = len(current_network)
        netsize2 = len(self.json_dumps(current_network))
        self.P("Compressed wl for {} nodes from {} to {} bytes (reduction {:.1f}%)".format(
          n_nodes, netsize, netsize2, 100.0 * (netsize - netsize2) / netsize if netsize > 0 else 0.0
        ))
      else:
        # no whitelist processing
        self.P("Not processing wl for {} nodes (total {} bytes full data, ETH_ENABLED={})...".format(
          n_nodes, netsize, self.const.ETH_ENABLED
        ))        
        dct_whitelist = {}
      #endif eth enabled
      # for this plugin only ALERTS should be used in UI/BE
      payload = self._create_payload(
        current_server=self.e2_addr,
        current_network=current_network,
        current_alerted=current_alerted,
        whitelist_map=dct_whitelist,
        message=message,
        status=message,
        current_ranking=current_ranking,
        current_new=current_new,
        is_supervisor=is_supervisor,
        send_current_network_each=self.send_current_network_each,
      )
      payload = self._maybe_prepare_netmon_payload(payload)
      self.__last_current_network_time = self.time()
    #endif should send 

    if self.cfg_log_full_info:
      self.P("Full info:\n{}".format(self.json.dumps(current_nodes, indent=4)))

    if self.cfg_log_info:
      self.P("Anomaly: {}, IsAlert: {}, IsNewAlert: {}, Alerted: {}, Ranking: {}".format(
        is_anomaly, self.alerter_is_alert(), self.alerter_is_new_alert(),
        list(alerted_nodes.keys()), str_ranking
      ))
      self.P("Alerter status: {}".format(self.get_alerter_status()))
    if self.alerter_is_new_alert():
      self.P("NetMon anomaly:\n********************\nAnomaly reported for {} nodes:\n{}\n ********************".format(
        len(alerted_nodes), self.json_dumps(alerted_nodes, indent=2)
      ))
    #endif show alerts
    return payload
