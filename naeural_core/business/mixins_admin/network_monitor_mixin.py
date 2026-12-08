from collections import Counter
from math import isfinite

# TODO: move all string to ratio1
class NMonConst:
  NMON_CMD_HISTORY = 'history'
  NMON_CMD_LAST_CONFIG = 'last_config'
  NMON_CMD_E2 = 'e2'
  NMON_CMD_REQUEST = 'request'
  NMON_RES_CURRENT_SERVER = 'current_server'
  NMON_RES_E2_TARGET_ID = 'e2_target_id'
  NMON_RES_E2_TARGET_ADDR = 'e2_target_addr'
  NMON_RES_NODE_HISTORY = 'node_history'
  NMON_RES_PIPELINE_INFO = 'e2_pipelines'

class _NetworkMonitorMixin:
  def __init__(self, *args, **kwargs):
    super().__init__(*args, **kwargs)
    self.__history = self.deque(maxlen=180)
    self.__active_nodes = set()
    self.__lost_nodes = self.defaultdict(int)
    return
  
  
  @property
  def active_nodes(self):
    return self.__active_nodes
  
  @property
  def all_nodes(self):
    return self.netmon.all_nodes

  def _convert_dct_from_addr_to_eeid_index(self, dct_addr_nodes):
    dct_eeid_lst_addrs = {}
    
    for addr in dct_addr_nodes:
      eeid = dct_addr_nodes[addr].get('eeid') or addr  # Reuse the identity from this complete row.
      if eeid not in dct_eeid_lst_addrs:
        dct_eeid_lst_addrs[eeid] = []
      dct_eeid_lst_addrs[eeid].append(dct_addr_nodes[addr])
    
    dct_eeid_nodes = {}
    for eeid in dct_eeid_lst_addrs:
      latest_info = sorted(dct_eeid_lst_addrs[eeid], key=lambda x:x['last_seen_sec'])[0]
      dct_eeid_nodes[eeid] = latest_info

    return dct_eeid_nodes
  
  def _add_to_history(self):
    """Track node liveness and append the available display rows.

    The configured address or alias index controls the displayed rows. Liveness
    observations remain associated with addresses even when aliases coincide.

    Parameters
    ----------
    None

    Returns
    -------
    tuple
      Display rows and newly observed display identities.

    Examples
    --------
    >>> rows, new_nodes = supervisor._add_to_history()  # doctest: +SKIP
    """
    unavailable = []  # Keep liveness monitoring independent of resource metadata.
    nodes = self.netmon.network_nodes_status(unavailable=unavailable)
    new_addresses = set()
    for key, row in nodes.items():
      addr = row['address']  # A display alias can identify multiple independently observed workers.
      alias = row.get('eeid')
      if not isinstance(alias, str) or not alias.strip():
        row['eeid'] = key  # Use an address when an adapter cannot supply a usable display string.
      if addr not in self.__active_nodes and row['last_seen_sec'] < self.cfg_supervisor_alert_time:
        new_addresses.add(addr)  # Account for each peer before choosing the display row for its alias.
    self.__active_nodes.update(new_addresses)
    self.__history.append(nodes)  # Keep the full set of usable address rows for ranking and diagnostics.

    processed_nodes = nodes if self.address_as_index else self._convert_dct_from_addr_to_eeid_index(nodes)
    new_nodes = []
    for row in processed_nodes.values():
      if row['address'] in new_addresses:
        new_nodes.append(row['eeid'])  # Display discoveries follow the same projection as the published rows.
        if self.cfg_log_info:
          self.P("New node {} ({}):\n{}".format(row['address'], row['eeid'], self.json.dumps(row, indent=4)))
    for addr in unavailable:
      # Start tracking even a newly observed peer whose optional telemetry has never produced a display row.
      age = self._last_seen_for_alert(addr)
      if age is not None and age < self.cfg_supervisor_alert_time:
        self.__active_nodes.add(self.netmon._add_address_prefix(addr))

    return processed_nodes, new_nodes
  
  
  def _last_seen_for_alert(self, addr):
    """Read the elapsed time since a trusted observation of one peer.

    A liveness reader failure leaves the existing alert state untouched.

    Parameters
    ----------
    addr : str
      Observed node address.

    Returns
    -------
    float or None
      Seconds since a valid observation, when available.

    Examples
    --------
    >>> age = supervisor._last_seen_for_alert(addr)  # doctest: +SKIP
    """
    try:
      age = self.netmon.network_node_last_seen(addr=addr, as_sec=True)
      # NetMon's legacy elapsed-time API returns this sentinel when liveness is unknown.
      return age if isfinite(age) and 0 <= age < 9999999999 else None
    except Exception:
      return None  # Continue evaluating other active peers.

  def _node_alias_for_display(self, addr):
    """Read the optional display alias of an observed address.

    Offline alerts and diagnostic logs still identify a peer when its alias reader is unavailable.

    Parameters
    ----------
    addr : str
      Observed node address.

    Returns
    -------
    str
      Readable alias or the original address.

    Examples
    --------
    >>> name = supervisor._node_alias_for_display(addr)  # doctest: +SKIP
    """
    try:
      alias = self.netmon.network_node_eeid(addr=addr)
      return alias if isinstance(alias, str) and alias.strip() else addr
    except Exception:
      return addr  # A display lookup cannot interrupt monitoring of other peers.

  def _supervisor_check(self):
    """Report previously active peers whose last observation exceeded the alert threshold.

    Optional diagnostics and resource data can be unavailable for an offline peer.
    Simultaneous outages use addresses when display aliases would be ambiguous.

    Parameters
    ----------
    None

    Returns
    -------
    tuple
      Whether an outage was observed and its per-node alert details.

    Examples
    --------
    >>> alert, nodes = supervisor._supervisor_check()  # doctest: +SKIP
    """
    outages = {}  # Preserve one independent observation per address until all alert labels are known.
    alias_counts = Counter()
    for addr in list(self.__active_nodes):
      last_seen_ago = self._last_seen_for_alert(addr)
      if last_seen_ago is None:
        continue  # Preserve earlier observations until a new liveness sample is available.
      if last_seen_ago > self.cfg_supervisor_alert_time:
        eeid = self._node_alias_for_display(addr)  # The outage was established from the address's last observation.
        try:
          uptime_sec = self.netmon.network_node_uptime(addr=addr, as_str=True)
        except Exception:
          uptime_sec = None  # Resource and uptime readers cannot cancel an observed outage.
        if self.cfg_log_info:
          # The aggregate uses unprefixed keys and may omit an unusable node altogether.
          status = self.__history[-1].get(self.bc.maybe_remove_prefix(addr)) if self.__history else None
          self.P(f"Found issue with {addr} ({eeid}), last seen {last_seen_ago}s ago. Status: {status}")
        alias_counts[eeid] += 1  # Only peers in this alert can make a shared display alias ambiguous.
        outages[addr] = (eeid, {
            'last_seen_sec' : round(last_seen_ago, 1),
            'uptime_sec' : uptime_sec,
        })
        self.__lost_nodes[addr] += 1
      else:
        if addr in self.__lost_nodes:
          del self.__lost_nodes[addr]
      #endif is active or not
    #endfor check if any "active" is not active anymore

    removed_nodes = []
    REMOVAL_THRESHOLD = 10
    for lost_addr in self.__lost_nodes:
      if self.__lost_nodes[lost_addr] > REMOVAL_THRESHOLD and lost_addr in self.__active_nodes:
        self.__active_nodes.remove(lost_addr)
        removed_nodes.append(lost_addr)
      #endif lost node is above the threshold
    #endfor clean lost nodes after a while
    if len(removed_nodes) > 0:
      self.P("Removed {} nodes from {} active nodes after {} fails: {}\nOngoing issues: {}".format(
        len(removed_nodes), len(self.__active_nodes), REMOVAL_THRESHOLD, 
        removed_nodes, {k:v for k,v in self.__lost_nodes.items() if k not in removed_nodes},
      ))
      #endif
    #endfor clean lost nodes after a while
    nodes = {}
    for addr in sorted(outages):  # Give payloads and operator messages a stable order.
      alias, details = outages[addr]
      # Reserve all alerted addresses so another peer's alias cannot overwrite or impersonate one.
      key = addr if alias_counts[alias] > 1 or alias in outages else alias
      nodes[key] = details
    return bool(nodes), nodes
    
  
  def _get_rankings(self):
    nodes = self.__history[-1]
    if self.cfg_exclude_self:
      nodes = {k:v for k,v in nodes.items() if k != self.e2_addr}
    # TODO: change to addresses later
    eeid_nodes = self._convert_dct_from_addr_to_eeid_index(nodes)
    ranking = [(eeid, eeid_nodes[eeid]['SCORE'], eeid_nodes[eeid]['last_seen_sec']) for eeid in eeid_nodes]
    ranking = sorted(ranking, key=lambda x:x[1], reverse=True)
    return ranking  
  
  
  def _exec_netmon_request(self, target_addr, request_type, request_options={}, data={}):
    if not isinstance(request_options, dict):
      request_options = {}
    if target_addr is not None:
      # NetMon stores node indexes without the `0xai_` prefix, while SDK users
      # commonly pass full addresses. Normalize at the command boundary so both
      # forms exercise the same API path.
      target_addr = self.bc.maybe_remove_prefix(target_addr)
    payload_params = {}
    elapsed_t = 0
    if target_addr not in self.all_nodes:
      self.P("Received `{}` request for missing node '{}'".format(
        request_type, target_addr), color='r'
      )
      return
    
    eeid = self.netmon.network_node_eeid(addr=target_addr)
    
    if request_type == NMonConst.NMON_CMD_HISTORY:
      step = request_options.get('step', 20)
      time_window_hours = request_options.get('time_window_hours', 24)
      if not isinstance(time_window_hours, int):
        time_window_hours = 24
      if not isinstance(step, int):
        step = 4
      minutes = time_window_hours * 60
      self.P("Received edge node history request for {}, step={}, hours={}".format(
        target_addr, step, minutes // 60
      ))
      start_t = self.time()
      info = self.netmon.network_node_history(
        addr=target_addr, hb_step=step, minutes=minutes,
        reverse_order=False
      )
      elapsed_t = round(self.time() - start_t, 5)
      payload_params[NMonConst.NMON_RES_NODE_HISTORY] = info
      
    elif request_type == NMonConst.NMON_CMD_LAST_CONFIG:
      self.P("Received edge node status request for '{}'".format(target_addr))
      info = self.netmon.network_node_pipelines(addr=target_addr)    
      payload_params[NMonConst.NMON_RES_PIPELINE_INFO] = info
      
    else:
      self.P("Network monitor on `{}` received invalid request type `{}` for target:address <{}:{}>".format(
        self.e2_addr, request_type, target_addr, eeid
        ), color='r'
      )
      return
    # construct the payload
    payload_params[NMonConst.NMON_CMD_REQUEST] = request_type
    payload_params[NMonConst.NMON_RES_CURRENT_SERVER] = self.e2_addr
    payload_params[NMonConst.NMON_RES_E2_TARGET_ADDR] = target_addr 
    payload_params[NMonConst.NMON_RES_E2_TARGET_ID] = eeid
    self.P("  Network monitor sending <{}> response to <{}>".format(request_type, target_addr))
    self.add_payload_by_fields(
      call_history_time=elapsed_t,
      command_params=data,
      **payload_params,
    )
    return
