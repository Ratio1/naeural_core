"""
TODO: change from ee_id-based to ee_addr-based

"""
import json
import os
import math
import re
import numpy as np

from time import time, sleep, monotonic
from copy import deepcopy
from collections import deque, OrderedDict
from itertools import islice
from datetime import datetime as dt, timedelta, timezone
from zoneinfo import ZoneInfo
from naeural_core import DecentrAIObject
from naeural_core import constants as ct
from naeural_core.bc import DefaultBlockEngine, BCct

from .epochs_manager import EpochsManager
from naeural_core.comm.heartbeat_ingress import CAPACITY_SAMPLED_AT, EXACT_MEMORY_AT

# Receiver-owned fields. Only the watermark survives a process restart.
CAPACITY_OBSERVATION = "DEPLOYMENT_CAPACITY_OBSERVATION"
CAPACITY_WATERMARK = "_DEPLOYMENT_CAPACITY_WATERMARK"


def _capacity_sender_time(heartbeat):
  """Read the worker clock for causal ordering within a signed capacity observation.

  Parameters
  ----------
  heartbeat : dict
    Decoded sender epoch or legacy timestamp and timezone.

  Returns
  -------
  float or None
    Seconds on the worker, or None for an incomplete or ambiguous observation.

  Examples
  --------
  >>> _capacity_sender_time({CAPACITY_SAMPLED_AT: 1792891800.0})
  1792891800.0
  """
  try:
    if CAPACITY_SAMPLED_AT in heartbeat:
      sampled = heartbeat[CAPACITY_SAMPLED_AT]  # The worker captures this epoch with CURRENT_TIME.
      return float(sampled) if type(sampled) in (float, int) and math.isfinite(sampled) and sampled >= 0 else None
    # Older workers send a wall timestamp and a timezone or an explicit numeric offset.
    wall = dt.fromisoformat(heartbeat[ct.HB.CURRENT_TIME])
    name = heartbeat.get(ct.PAYLOAD_DATA.EE_TZ)
    offset = str(heartbeat.get(ct.PAYLOAD_DATA.EE_TIMEZONE, "")).removeprefix("UTC").replace("--", "-")
    zone = ZoneInfo(name) if name else timezone(timedelta(hours=float(offset or "0")))
    candidates = {wall.replace(tzinfo=zone, fold=f).timestamp() for f in (0, 1)}
    if len(candidates) == 1 and (name or offset):
      return candidates.pop()
    # Resolve repeated autumn wall times only when the signed offset identifies the fold.
    explicit = wall.replace(tzinfo=timezone(timedelta(hours=float(offset)))).timestamp()
    return explicit if explicit in candidates else None
  except (KeyError, ValueError, TypeError, OSError, OverflowError):
    return None


UNUSEFULL_HB_KEYS = [
  ct.HB.DEVICE_LOG,
  ct.HB.ERROR_LOG,
  ct.HB.TIMERS,
]

# Fields kept in every stored heartbeat except each node's newest one, which
# stays complete. These are the values NetMon reads from history plus resource
# numbers useful when debugging the last two hours. Any other field is dropped
# from history, so a new time-series field must be added here.
HISTORY_HB_KEYS = (
  ct.HB.CURRENT_TIME,
  ct.HB.RECEIVED_TIME,
  ct.PAYLOAD_DATA.EE_TIMESTAMP,
  ct.PAYLOAD_DATA.EE_TIMEZONE,
  CAPACITY_SAMPLED_AT,  # Distinguish authenticated frames with identical wall times in the recent window.
  ct.HB.CPU_USED,
  ct.HB.AVAILABLE_MEMORY,
  ct.HB.GPUS,
  ct.HB.DEVICE_STATUS,
  ct.HB.TEMPERATURE_INFO,
  ct.HB.PROCESS_MEMORY,
  ct.HB.AVAILABLE_DISK,
  ct.HB.COMM_INFO.IN_KB,
  ct.HB.COMM_INFO.OUT_KB,
  ct.HB.SERVING_PIDS,
  ct.HB.IS_ALERT_RAM,
  ct.HB.EE_HB_TIME,
)

# Nodes silent for longer than this keep only their newest heartbeat.
HISTORY_OFFLINE_TRIM_SECONDS = 24 * 60 * 60

class NetMonCt:
  PIPELINES = 'pipelines'
  PLUGINS_STATUSES = 'plugins_statuses'
  TIMESTAMP = 'timestamp'
  PLUGINS = 'plugins'
  INITIATOR = 'initiator'
  OWNER = 'owner'
  LAST_CONFIG = 'last_config'
  PLUGIN_INSTANCE = 'instance'
  PLUGIN_START = 'start'
  PLUGIN_LAST_ERROR = 'last_error'
  PLUGIN_LAST_ALIVE = 'last_alive'
  IS_DEEPLOYED = 'is_deeployed'
  DEEPLOY_SPECS = 'deeploy_specs'
  INSTANCE_CONF = 'instance_conf'
  PIPELINE_DATA = 'pipeline_data'


def exponential_score(left, right, val, right_is_better=False, normed=False):
  """
  Score a value on a 50-step scale between two bounds.

  The range ``[left, right]`` is split into 50 evenly spaced points, and the
  points get scores from 100 (best) down to 1 (worst) in equal steps; despite
  the name, the steps are linear (see the ``np.geomspace`` TODO). When smaller
  values are better, the result is the score of the first point, walking from
  ``left``, that ``val`` is at or below. When larger values are better, it is
  the score of the first point, walking from ``right``, that ``val`` is at or
  above. A value past the worse bound matches no point and scores 0. The
  network monitor uses it for the uptime trust of every node and for three GPU
  capability scores of every GPU node.

  The comparison is done directly on the numbers. The previous version built a
  text such as ``"57.3<=48.9795918367347"`` and ran ``eval()`` on it at every
  step, up to 50 compiles per call, which was 5-11 % of the network monitor's
  profiler samples on production oracles. A NaN or infinite value printed as
  ``nan`` or ``inf``, so ``eval()`` raised ``NameError`` and aborted the whole
  network status pass.

  Parameters
  ----------
  left : float
    Lower bound of the scale.
  right : float
    Upper bound of the scale.
  val : float
    Value to score. Ints, bools and numpy floats are compared as numbers.
    NaN scores 0. An infinity scores like any finite value past the same
    bound: 100 past the better bound, 0 past the worse one.
  right_is_better : bool, optional
    True when larger values are better, so ``right`` and above score 100.
    Default False: smaller values are better, so ``left`` and below score 100.
  normed : bool, optional
    True to divide the score by 100.1, which gives a value between 0 and 1
    (0.999 at best, 0.00999 at worst). Default False.

  Returns
  -------
  numpy.float64 or int
    The score of the matched point, from 100 down to 1 (divided by 100.1 when
    ``normed``), as ``numpy.float64``. The int ``0`` when no point matches,
    that is when ``val`` is past the worse bound or is NaN.

  Notes
  -----
  For finite floats, ints, bools and ``numpy.float64`` values the result is
  the same as the old ``eval()`` version (checked over the callers' bounds,
  the edges and random values). Callers round the result themselves.

  Examples
  --------
  >>> float(round(exponential_score(0, 100, 50), 2))
  49.49
  >>> exponential_score(0, 100, 101)
  0
  >>> float(round(exponential_score(0, 240, 120, right_is_better=True, normed=True), 3))
  0.494
  >>> exponential_score(0, 100, float("nan"))
  0
  """
  num = 50
  interval = np.linspace(left, right, num=num)
  scores = np.linspace(100, 1, num=num) # TODO try with np.geomspace
  if right_is_better:
    rng = range(len(interval)-1, -1, -1)
  else:
    rng = range(len(interval))

  for s,i in enumerate(rng):
    # Compare the numbers: eval() of the printed values gave the same result for finite
    # values, cost a compile per step and raised on NaN/inf, aborting the status pass.
    res = (val >= interval[i]) if right_is_better else (val <= interval[i])
    if res:
      if normed:
        return scores[s] / 100.1
      else:
        return scores[s]

  return 0
#enddef


def _safe_float(value, default=None, allow_negative=False):
  if value is None or isinstance(value, bool):
    return default
  try:
    value = float(value)
  except (TypeError, ValueError):
    return default
  if not math.isfinite(value):
    return default
  if not allow_negative and value < 0:
    return default
  return value


def _safe_bool(value, default=False):
  if isinstance(value, bool):
    return value
  if isinstance(value, str):
    value = value.strip().lower()
    if value in {"1", "true", "yes", "y"}:
      return True
    if value in {"0", "false", "no", "n", ""}:
      return False
    return default
  if isinstance(value, (int, float)) and not isinstance(value, bool):
    if not math.isfinite(value):
      return default
    if value in (0, 1):
      return bool(value)
  return default


def _safe_summary_supervisor_bool(value, default=None):
  if isinstance(value, str) and value.strip() == "":
    return default
  return _safe_bool(value, default=default)


def _safe_str_list(value):
  if not isinstance(value, list):
    return []
  return [item for item in value if isinstance(item, str)]


def parse_heartbeat_time(text):
  """
  Parse a heartbeat timestamp written in ``ct.HB.TIMESTAMP_FORMAT``.

  ``datetime.strptime`` consults the locale on every call and is slow; node
  status is computed from thousands of stored heartbeats, so this parse was a
  large share of the interpreter time of an oracle. ``fromisoformat`` reads
  the same 26-character text far faster. Anything else is left to
  ``strptime``, including its errors.

  The heartbeat history walk re-parses the ``RECEIVED_TIME`` of every stored
  heartbeat on every status pass; with ``strptime`` that walk was 14-16 % of
  the interpreter time of production oracles. For the text that
  ``RECEIVED_TIME`` is written in, the result is identical.

  Parameters
  ----------
  text : str
    Timestamp such as ``2026-01-31 23:59:59.123456``, normally the
    ``RECEIVED_TIME`` stored with a heartbeat, which is written with
    ``strftime(ct.HB.TIMESTAMP_FORMAT)`` and is always 26 characters long.

  Returns
  -------
  datetime
    Naive datetime, exactly as ``strptime`` returns it.

  Raises
  ------
  ValueError
    When ``text`` is a string that ``strptime`` cannot read with
    ``ct.HB.TIMESTAMP_FORMAT``, as before.
  TypeError
    When ``text`` is not a string (for example None), as before.

  Notes
  -----
  Only a 26-character string whose parse has no UTC offset takes the fast
  path; a 26-character text with an offset such as
  ``2026-01-31 23:59:59.123+02`` falls through to ``strptime`` and is
  rejected as before. ``fromisoformat`` also accepts a few other
  26-character texts that ``strptime`` would reject, such as any other single
  character between date and time (``T`` or ``_``) or, on Python 3.11 and
  later, a comma before the microseconds. Stored heartbeats never use them,
  because ``RECEIVED_TIME`` is always written with ``ct.HB.TIMESTAMP_FORMAT``.

  Examples
  --------
  >>> parse_heartbeat_time("2026-01-31 23:59:59.123456")
  datetime.datetime(2026, 1, 31, 23, 59, 59, 123456)
  >>> parse_heartbeat_time("2026-01-31 23:59:59.5")
  datetime.datetime(2026, 1, 31, 23, 59, 59, 500000)
  """
  # Only a 26-character string, the length of the RECEIVED_TIME text, tries the fast path below.
  if isinstance(text, str) and len(text) == 26:
    try:
      # fromisoformat skips the per-call locale lookup of strptime; the history walk parses every
      # stored heartbeat on every status pass, and with strptime the walk was 14-16 % of oracle time.
      parsed = dt.fromisoformat(text)
      if parsed.tzinfo is None:
        # A naive result is exactly what strptime gives for this format; a text with a UTC
        # offset falls through so that strptime rejects it as it always did.
        return parsed
    except ValueError:
      pass
  # Any other shape, an offset or a fast-path failure keeps the old strptime behaviour,
  # including its ValueError or TypeError, so callers see no change in errors.
  return dt.strptime(text, ct.HB.TIMESTAMP_FORMAT)


NETMON_MUTEX = 'NETMON_MUTEX'

NETMON_DB = 'db.pkl'
NETMON_DB_SUBFOLDER = 'network_monitor'
NETMON_DUPLICATE_TS_CHECK_LAST = 10

ERROR_ADDRESS = '0xai_unknownunknownunknown'
MISSING_ID = 'missing_id'
SUMMARY_NOT_SELECTED = object()
SUMMARY_FIELD_MISSING = object()

class NetworkMonitor(DecentrAIObject):
  
  HB_HISTORY = 2 * 60 * 60 // 10  # 2 hours of history with 10 seconds intervals
  


  def __init__(
    self,
    log,
    node_name,
    node_addr,
    epoch_manager=None,
    blockchain_manager=None,
    environment_variables=None,
    **kwargs,
  ):
    self.node_name = node_name
    self.node_addr = node_addr
    self._environment_variables = environment_variables or {}
    self.__next_status_error_log = 0  # Bound diagnostics across all failing status readers.
    self.__network_heartbeats = {}
    self.__capacity_requests = {}  # Receiver-local, expiring requests for authentication in diagnostic-only mode.
    self.network_hashinfo = {}
    self.__network_summary_statuses = {}
    # Cache immutable key derivations only while these nodes keep appearing in accepted reports.
    self.__summary_keys = OrderedDict()
    self.__summary_nodes_by_eth = {}
    # simple pipeline caching mechanism for live node monitoring
    self.__nodes_pipelines = {} 
    self.__registered_hb_pipelines = 0
    self.state_already_loaded = False
    self.__registered_direct_pipelines = 0
    # end simple pipeline caching mechanism
    self.__epoch_manager = epoch_manager
    self.__blockchain_manager = blockchain_manager
    super(NetworkMonitor, self).__init__(log=log, prefix_log='[NMON]', **kwargs)    
    return


  @property
  def network_summary_status_enabled(self):
    explicit_value = self.__env_value("EE_NETMON_USE_SUMMARY_STATUS", "NETMON_USE_SUMMARY_STATUS")
    if explicit_value is not None:
      return self.__env_bool(value=explicit_value)
    return self.__env_bool(
      "EE_NETMON_ORACLE_ONLY_HEARTBEAT_MODE",
      "NETMON_ORACLE_ONLY_HEARTBEAT_MODE",
      default=False,
    ) and not self.__is_supervisor_node


  @property
  def __is_supervisor_node(self):
    return self.__env_bool("EE_SUPERVISOR", "IS_SUPERVISOR_NODE", default=False)


  def __env_value(self, *keys, default=None):
    env = self._environment_variables or {}
    for key in keys:
      if key in env:
        return env[key]
      if key in os.environ:
        return os.environ[key]
    return default


  def __env_bool(self, *keys, value=None, default=False):
    if value is None:
      value = self.__env_value(*keys, default=default)
    if hasattr(self.log, "str_to_bool"):
      return self.log.str_to_bool(value)
    if isinstance(value, str):
      return value.strip().lower() in ["1", "true", "yes", "y", "on"]
    return bool(value)


  @property
  def network_summary_ttl_seconds(self):
    try:
      value = self.__env_value(
        "EE_NETMON_SUMMARY_TTL_SECONDS",
        "NETMON_SUMMARY_TTL_SECONDS",
        default=180,
      )
      return int(value)
    except Exception:
      return 180


  @property
  def all_heartbeats(self):
    # Public callers must not receive the live heartbeat cache: mutating the
    # returned structure would otherwise corrupt netmon state for all readers.
    with self.log.managed_lock_resource(NETMON_MUTEX):
      snapshot = {
        addr: (list(hb_deque), hb_deque.maxlen)
        for addr, hb_deque in self.__network_heartbeats.items()
      }
    return {
      addr: deque((deepcopy(hb) for hb in heartbeats), maxlen=maxlen)
      for addr, (heartbeats, maxlen) in snapshot.items()
    }


  @property
  def all_nodes(self):
    """
    Returns the list of all remote nodes that are available or not.
    Returns
    -------
    list[str]
        The list of all remote nodes that are available or not.
    """
    return self.__network_nodes_list()


  @property
  def available_nodes(self):
    """
    Returns the list of remote nodes that are available.
    Returns
    -------
    list[str]
        The list of remote nodes that are available.
    """
    return [x for x in self.all_nodes if self.network_node_is_available(x)]
  
  @property
  def available_nodes_prefixed(self):
    """
    Returns the list of remote nodes that are available with the prefix.
    Returns
    -------
    list[str]
        The list of remote nodes that are available.
    """
    return [self._add_address_prefix(x) for x in self.all_nodes if self.network_node_is_available(x)]

  @property
  def accessible_nodes(self):
    """
    Returns the list of remote nodes that allow the current node to connect to them.

    Returns
    -------
    list[str]
        The list of remote nodes that allow the current node to connect to them.
    """
    return [x for x in self.available_nodes if self.network_node_is_accessible(x)]

  @property
  def epoch_manager(self):
    return self.__epoch_manager


  def startup(self):
    if self.__blockchain_manager is None:
      self.P("Blockchain manager not available", color='r')
      self.__blockchain_manager = DefaultBlockEngine(
        log=self.log,
        name=self.node_name,
        config={}, # use default blockchain config
      )

    self.network_load_status()    

    self.P(f"Initializing Network Monitor on {self.node_addr}", boxed=True)
    if self.__epoch_manager is None:
      self.__epoch_manager = EpochsManager(log=self.log, owner=self)

    return

  
  def _set_network_heartbeats(self, network_heartbeats):
    with self.log.managed_lock_resource(NETMON_MUTEX):

      new_network_heartbeats = {}
      need_sorting = []

      if isinstance(network_heartbeats, dict):
        for addr in network_heartbeats:
          __addr_no_prefix = self.__remove_address_prefix(addr) 

          if __addr_no_prefix not in new_network_heartbeats:
            new_network_heartbeats[__addr_no_prefix] = []
          else:
            # this can be triggered only if the same edge node has been using multiple prefixes
            # for the same public key address
            self.P("Found multiple entries for address with no prefix: {}. This entry will require sorting".format(__addr_no_prefix), color='r')
            need_sorting.append(__addr_no_prefix)
          new_network_heartbeats[__addr_no_prefix].extend(network_heartbeats[addr])
        # endfor loop through network heartbeats entries

        for addr_no_prefix in need_sorting:
          # sort the heartbeats by sent time
          new_network_heartbeats[addr_no_prefix] = sorted(
            new_network_heartbeats[addr_no_prefix], 
            key=lambda x: x[ct.HB.CURRENT_TIME],
          )
        # end for sort required entries

        for addr_no_prefix in new_network_heartbeats:
          heartbeats = new_network_heartbeats[addr_no_prefix]
          if self.__heartbeat_age_seconds(heartbeats[-1]) > HISTORY_OFFLINE_TRIM_SECONDS:
            heartbeats = heartbeats[-1:]
          # also compacts files saved before HISTORY_HB_KEYS existed
          heartbeats[:-1] = [self.__compact_history_heartbeat(hb) for hb in heartbeats[:-1]]
          heartbeats[-1].pop(CAPACITY_OBSERVATION, None)  # A saved measurement has no new receipt.
          heartbeats[-1].pop(EXACT_MEMORY_AT, None)  # A saved snapshot cannot establish a parser after restart.
          for key_to_delete in UNUSEFULL_HB_KEYS:
            heartbeats[-1].pop(key_to_delete, None)

          new_network_heartbeats[addr_no_prefix] = deque(heartbeats, maxlen=self.HB_HISTORY)
        # endfor pop repeating info

        self.__network_heartbeats = new_network_heartbeats
      else:
        self.P("Error setting network heartbeats. Invalid type: {}".format(type(network_heartbeats)), color='r')
    # endwith lock
    return 


  def __remove_address_prefix(self, addr):
    """Remove the address prefix if it exists"""
    return self.__blockchain_manager.maybe_remove_prefix(addr)


  def __remove_summary_address_prefix(self, addr):
    if not isinstance(addr, str):
      return None
    addr_lower = addr.lower()
    for prefix in ("0xai_", "aixp_"):
      if addr_lower.startswith(prefix):
        return addr[len(prefix):]
    return self.__remove_address_prefix(addr)
  
  
  def _add_address_prefix(self, addr):
    """Add the address prefix if it doesn't exist"""
    return self.__blockchain_manager._add_prefix(addr)
  
  
  def node_address_to_eth_address(self, addr):
    return self.__blockchain_manager.node_address_to_eth_address(addr)


  def __compact_history_heartbeat(self, hb):
    """
    Build the reduced heartbeat kept in history.

    Parameters
    ----------
    hb : dict
      Stored heartbeat that is no longer the node's newest one.

    Returns
    -------
    dict
      New dict holding only `HISTORY_HB_KEYS`. Values are not copied.

    Notes
    -----
    Keys are taken from `HISTORY_HB_KEYS`, so every history heartbeat shares
    the same key objects in memory and in the pickled file, instead of the
    per-heartbeat strings created by `json.loads`.
    """
    compact_hb = {key: hb[key] for key in HISTORY_HB_KEYS if key in hb}
    temperature_info = compact_hb.get(ct.HB.TEMPERATURE_INFO)
    if isinstance(temperature_info, dict) and "message" in temperature_info:
      # The sensor status text is one of a few fixed messages; readings stay.
      compact_hb[ct.HB.TEMPERATURE_INFO] = {
        key: value for key, value in temperature_info.items() if key != "message"
      }
    return compact_hb


  def __heartbeat_age_seconds(self, hb, dt_now=None):
    """
    Return the seconds elapsed since a heartbeat was received.

    Parameters
    ----------
    hb : dict
      Stored heartbeat.
    dt_now : datetime, optional
      Reference local time. Defaults to now.

    Returns
    -------
    float
      Elapsed seconds, using `RECEIVED_TIME` in local time when present and
      the sender's `EE_TIMESTAMP` and timezone otherwise.
    """
    ts = hb.get(ct.HB.RECEIVED_TIME)
    tz = self.log.timezone

    if ts is None:
      # if heartbeat is too old, we can't know when it was received
      # so we use the timestamp of the heartbeat
      ts = hb[ct.PAYLOAD_DATA.EE_TIMESTAMP]
      tz = hb.get(ct.PAYLOAD_DATA.EE_TIMEZONE)

    dt_remote_to_local = self.log.utc_to_local(ts, tz, fmt=ct.HB.TIMESTAMP_FORMAT)
    if dt_now is None:
      dt_now = dt.now()
    return dt_now.timestamp() - dt_remote_to_local.timestamp()


  def __pop_repeating_info_from_previous_heartbeat(self, addr):
    __addr_no_prefix = self.__remove_address_prefix(addr)
    hb_deque = self.__network_heartbeats[__addr_no_prefix]
    if len(hb_deque) < 2:
      return
    hb_deque[-2] = self.__build_compacted_history_heartbeat(hb_deque[-2])
    return


  def __decode_heartbeat_data(self, data):
    """
    Build the heartbeat dict used by netmon without consuming the caller payload.

    MQTT/communication code may still pass the original payload to other
    subsystems after netmon registration. Work on a local envelope copy so the
    compressed ``ENCODED_DATA`` field is not popped from caller-owned data.
    """
    hb_data = dict(data)
    owned_keys = set()
    missing = object()
    str_data = hb_data.pop(ct.HB.ENCODED_DATA, missing)
    if str_data is not missing:
      dct_hb = json.loads(self.log.decompress_text(str_data))
      hb_data.update(dct_hb)
      # json.loads creates fresh containers, so these values are already
      # detached from the communication payload and can be stored directly.
      owned_keys.update(dct_hb.keys())
    return hb_data, owned_keys


  def __prepare_local_heartbeat(
    self, addr, data, local_timezone, require_current_time=False,
  ):
    """
    Validate and canonicalize one decoded local self-heartbeat.

    Local loopback runs before the communication layer adds transport metadata,
    so the decoded ``CURRENT_TIME`` is the authoritative timestamp.
    """
    embedded_addr = data.get(ct.HB.EE_ADDR)
    if embedded_addr is not None and not isinstance(embedded_addr, str):
      self.P("Ignoring local heartbeat with malformed embedded address.", color="r")
      return False

    owner_addr = self.__remove_address_prefix(self.node_addr)
    heartbeat_addr = self.__remove_address_prefix(addr)
    embedded_addr = (
      self.__remove_address_prefix(embedded_addr)
      if embedded_addr is not None else owner_addr
    )
    if heartbeat_addr != owner_addr or embedded_addr != owner_addr:
      self.P(
        "Ignoring non-owner local heartbeat registration for address {}.".format(addr),
        color="r",
      )
      return False

    current_time = data.get(ct.HB.CURRENT_TIME)
    if current_time is None and not require_current_time:
      # Preserve the legacy uncompressed local-call contract. Compressed
      # heartbeats must use CURRENT_TIME from their decoded canonical payload.
      current_time = data.get(ct.PAYLOAD_DATA.EE_TIMESTAMP)
    if not isinstance(current_time, str):
      self.P("Ignoring local heartbeat without a valid timestamp.", color="r")
      return False
    try:
      dt.strptime(current_time, ct.HB.TIMESTAMP_FORMAT)
    except ValueError:
      self.P("Ignoring local heartbeat with malformed timestamp.", color="r")
      return False

    # Compressed heartbeats always reach here with decoded CURRENT_TIME;
    # uncompressed legacy callers may provide the equivalent EE_TIMESTAMP.
    data[ct.PAYLOAD_DATA.EE_TIMESTAMP] = current_time
    data[ct.PAYLOAD_DATA.EE_TIMEZONE] = local_timezone
    return True


  def __build_hb_storage_snapshot(self, hb, owned_keys=None):
    """
    Detach a heartbeat before storing it in history.

    For compressed heartbeats most large values come from freshly decoded JSON
    and are owned by this call. Only values inherited from the caller envelope
    still need a deepcopy to preserve the old no-aliasing contract.
    """
    owned_keys = owned_keys or set()
    return {
      key: value if key in owned_keys else deepcopy(value)
      for key, value in hb.items()
    }


  def __build_compacted_history_heartbeat(self, hb):
    """
    Return a compacted replacement for a historical heartbeat.

    Do not mutate the existing stored dict in-place: readers may already hold a
    reference returned by ``network_node_last_heartbeat`` / history helpers. The
    compact dict keeps only ``HISTORY_HB_KEYS``, then we only deepcopy the
    smaller retained values to avoid sharing nested objects with old readers.
    """
    hb_compact = self.__compact_history_heartbeat(hb)
    return {
      key: deepcopy(value)
      for key, value in hb_compact.items()
    }
  
  
  def __register_node_pipelines(self, addr, pipelines, plugins_statuses=None, verbose=False):
    if isinstance(pipelines, list) and len(pipelines) > 0:      
      __addr_no_prefix = self.__remove_address_prefix(addr)
      if __addr_no_prefix not in self.__nodes_pipelines:
        self.__nodes_pipelines[__addr_no_prefix] = {
        }
      self.__nodes_pipelines[__addr_no_prefix][NetMonCt.PIPELINES] = pipelines
      self.__nodes_pipelines[__addr_no_prefix][NetMonCt.PLUGINS_STATUSES] = plugins_statuses
      self.__nodes_pipelines[__addr_no_prefix][NetMonCt.TIMESTAMP] = time()
      if verbose:
        self.P(f"Registered {len(pipelines)} pipelines for node {addr}")
    else:
      if verbose:
        self.P(f"No pipelines available for node {addr}: {pipelines}", color='r')
    return
  
  
  def __maybe_register_hb_pipelines(self, addr, hb):
    """Register the pipelines if available - will be used for pipeline monitoring"""
    __addr_no_prefix = self.__remove_address_prefix(addr)
    pipelines = hb.pop(ct.HB.PIPELINES, None)
    if isinstance(pipelines, list) and len(pipelines) > 0:
      plugins_statuses = hb.pop(ct.HB.ACTIVE_PLUGINS, [])
      self.__register_node_pipelines(addr, pipelines, plugins_statuses=plugins_statuses)
      self.__registered_hb_pipelines += 1
    return
  

  def __register_heartbeat(
    self,
    addr,
    data,
    update_received_time=True,
    local_timezone=None,
    local_owner_only=False,
    exact_memory_at=None,
    capacity_received_at=None,
  ):
    """
    Register a heartbeat in the local network monitor cache.

    Parameters
    ----------
    addr : str
      Remote node address.
    data : dict
      Heartbeat payload.
    update_received_time : bool, optional
      If True, stamp the heartbeat with the local receive time before storing
      it. Use False for internal replay paths that should preserve the
      existing receive-time semantics.
    local_timezone : str, optional
      When provided, canonicalize a locally generated heartbeat's timestamp
      before duplicate detection and storage. Local loopback occurs before the
      communication layer adds transport timestamp metadata.
    local_owner_only : bool, optional
      Validate the decoded heartbeat as owner-only local data before mutating
      NetMon history. Malformed compressed local payloads are rejected safely.
    exact_memory_at : int, optional
      Verified observation of the worker's exact memory parser.
    capacity_received_at : float, optional
      Receiver epoch captured at queue admission for a verified direct heartbeat.

    Returns
    -------
    dict or None
      The decoded heartbeat view when the heartbeat is accepted and stored.
      None when it is rejected or dropped as a recent duplicate.

    Examples
    --------
    >>> monitor.register_heartbeat("worker", heartbeat)  # doctest: +SKIP
    """
    has_encoded_data = ct.HB.ENCODED_DATA in data
    if local_owner_only:
      try:
        data, owned_keys = self.__decode_heartbeat_data(data)
      except Exception:
        self.P("Ignoring malformed compressed local heartbeat.", color="r")
        return None
      if not self.__prepare_local_heartbeat(
        addr,
        data,
        local_timezone,
        require_current_time=has_encoded_data,
      ):
        return None
    else:
      data, owned_keys = self.__decode_heartbeat_data(data)
    if local_timezone is not None and not local_owner_only:
      data.setdefault(ct.PAYLOAD_DATA.EE_TIMESTAMP, data.get(ct.HB.CURRENT_TIME))
      data.setdefault(ct.PAYLOAD_DATA.EE_TIMEZONE, local_timezone)

    # Only live ingress can attach an authenticated remote observation. A replay or a summary cannot restore one.
    if local_owner_only and callable(getattr(ct, "DEPLOYMENT_MEMORY_LIMITS", None)):
      exact_memory_at = data.get(EXACT_MEMORY_AT)  # The local heartbeat was built by this process.
    if type(exact_memory_at) is int:
      data[EXACT_MEMORY_AT] = exact_memory_at
    else:
      data.pop(EXACT_MEMORY_AT, None)  # Remove legacy, unverified and persisted values after decoding.

    data.pop(CAPACITY_OBSERVATION, None)  # Discard wire values, including those from a compressed payload.
    data.pop(CAPACITY_WATERMARK, None)
    sampled = _capacity_sender_time(data) if type(capacity_received_at) in (float, int) else None
    if sampled is None:
      data.pop(CAPACITY_SAMPLED_AT, None)  # Only valid authenticated epochs participate in duplicate detection.

    __addr_no_prefix = self.__remove_address_prefix(addr) 
    
    # we remove any extra bloaded info from the HB inside the network monitor
    for key_to_delete in UNUSEFULL_HB_KEYS:
      data.pop(key_to_delete, None)
    # end remove

    with self.log.managed_lock_resource(NETMON_MUTEX):
      if __addr_no_prefix not in self.__network_heartbeats:
        self.P('First heartbeat observed for a new node.', color='y')  # Wire identity labels can contain arbitrary input.
        self.__network_heartbeats[__addr_no_prefix] = deque(maxlen=self.HB_HISTORY)
      #endif
      hb_deque = self.__network_heartbeats[__addr_no_prefix]
      watermark = hb_deque[-1].get(CAPACITY_WATERMARK) if hb_deque else None  # Carry the last verified worker time.
      newer_capacity = sampled is not None and (watermark is None or sampled > watermark)
      remote_ts = data.get(ct.PAYLOAD_DATA.EE_TIMESTAMP)
      epoch = data.get(CAPACITY_SAMPLED_AT)  # Legacy frames retain wall-time duplicate detection.
      if remote_ts is not None:
        # Check a small recent window for duplicated MQTT QoS 1 deliveries.
        # Looking back 10 heartbeats is conservative safety and likely more than
        # strictly necessary, but it avoids maintaining extra dedup state.
        for prev_hb in islice(reversed(hb_deque), NETMON_DUPLICATE_TS_CHECK_LAST):
          if prev_hb.get(ct.PAYLOAD_DATA.EE_TIMESTAMP) != remote_ts:
            continue  # Different transport wall timestamps cannot be duplicates.
          previous_epoch = prev_hb.get(CAPACITY_SAMPLED_AT)
          # A legacy or diagnostic entry may lack an epoch. Admit only newer verified epochs across a collision.
          if epoch is None or not newer_capacity or epoch == previous_epoch:
            return None
      # Store a detached snapshot. For normal compressed heartbeats this avoids
      # deep-copying the freshly decoded payload while still protecting against
      # caller-owned envelope objects being mutated elsewhere.
      hb_work = self.__build_hb_storage_snapshot(data, owned_keys=owned_keys)
      if newer_capacity:
        hb_work[CAPACITY_OBSERVATION] = [sampled, capacity_received_at]  # Reordered frames cannot renew freshness.
        watermark = sampled
      if watermark is not None:
        hb_work[CAPACITY_WATERMARK] = watermark  # Keep the fence even across unsigned or out-of-order diagnostics.
      if update_received_time:
        # save the timestamp when received the heartbeat,
        # helpful to know when computing the availability score
        # this data is saved using the local time and could "appear" different
        # from the timestamp in the heartbeat due to zone differences
        # when reconstructing RECEIVED_TIME we will use local timezone
        hb_work[ct.HB.RECEIVED_TIME] = dt.now().strftime(ct.HB.TIMESTAMP_FORMAT)
      # now register pipelines if avail (will pop from hb_work)
      self.__maybe_register_hb_pipelines(addr, hb_work)
      hb_deque.append(hb_work)
      # now remove the extra info from the previous heartbeat
      # this is done to avoid having the same info in multiple sequential heartbeats
      self.__pop_repeating_info_from_previous_heartbeat(addr)
    # endwith lock
    return data


  def get_box_heartbeats(self, addr, return_copy=True):
    __addr_no_prefix = self.__remove_address_prefix(addr) 
    with self.log.managed_lock_resource(NETMON_MUTEX):
      if __addr_no_prefix not in self.__network_heartbeats:
        # Summary-only nodes are intentionally not materialized as fake
        # heartbeat histories. Callers that ask for history receive an empty
        # series instead of corrupting consensus evidence or crashing.
        heartbeats = []
      else:
        heartbeats = list(self.__network_heartbeats[__addr_no_prefix])
    if return_copy:
      # This is a public API. Keep copies outside the lock to avoid blocking
      # heartbeat registration while large histories are cloned for callers.
      heartbeats = [deepcopy(hb) for hb in heartbeats]
    box_heartbeats = deque(heartbeats, maxlen=self.HB_HISTORY)
    return box_heartbeats

  def start_timer(self, tmr_id):
    return self.log.start_timer(tmr_id, section="NetworkMonitor")
  
  def end_timer(self, tmr_id):
    return self.log.end_timer(tmr_id, section="NetworkMonitor")

  # Helper protected methods section
  if True:
    def __network_nodes_list(self, from_hb=False):
      if self.__network_heartbeats is None:
        return []

      with self.log.managed_lock_resource(NETMON_MUTEX):
        nodes_addrs = list(self.__network_heartbeats.keys())
        if from_hb:
          collected_addrs = []
          for key in nodes_addrs:
            hb = self.__network_heartbeats.get(key, [{}])[-1]
            addr = hb.get(ct.HB.EE_ADDR, None)
            if addr is not None:
              collected_addrs.append(addr)
          # end for
          nodes_addrs = collected_addrs
        # endif from_hb

      if not from_hb:
        nodes_addrs.extend(self.__network_summary_nodes_list())

      return list(dict.fromkeys(nodes_addrs))

    def __network_node_past_hearbeats_by_number(self, addr, nr=1, reverse_order=True):
      addr = self.__remove_address_prefix(addr)
      if addr not in self.__network_nodes_list():
        self.P("`_network_node_past_hearbeats_by_number`: ADDR '{}' not available".format(addr))
        return
      
      box_heartbeats = self.get_box_heartbeats(addr, return_copy=False)
      if reverse_order:
        lst_heartbeats = list(reversed(box_heartbeats))[:nr]
      else:
        lst_heartbeats = box_heartbeats[-nr:]
      return lst_heartbeats

    def __network_node_past_heartbeats_by_interval(
      self, addr, minutes=60, dt_now=None, reverse_order=True,
      debug_unavailable=False
    ):
      """
      Return the heartbeats a node sent within the last ``minutes``.

      Walks the node's stored heartbeat history from the newest entry back
      and stops at the first heartbeat that is older than the window or dated
      after ``dt_now``, so the result is the unbroken run of recent
      heartbeats. The time of a heartbeat is its ``RECEIVED_TIME`` (local
      time, written when it arrived) when present, otherwise the sender's
      ``CURRENT_TIME`` converted from the sender's timezone to local time.

      Most per-node status values (CPU, memory, disk, GPU, last valid
      heartbeat) are computed from this walk, for every node on every status
      pass, so it re-parses each stored timestamp again and again.
      ``RECEIVED_TIME`` is parsed with ``parse_heartbeat_time`` instead of
      ``strptime``: the ``strptime`` parse made this walk 14-16 % of the
      interpreter time of production oracles, and the results are identical.

      Parameters
      ----------
      addr : str
        Node address, with or without the address prefix.
      minutes : float, optional
        Length of the window in minutes, counted back from ``dt_now``.
        Default 60.
      dt_now : datetime, optional
        Naive local time the window ends at. None (the default) uses
        ``datetime.now()``.
      reverse_order : bool, optional
        True (the default) returns the newest heartbeat first; False returns
        them oldest first.
      debug_unavailable : bool, optional
        True to log a message when the node has no stored heartbeat history.
        Default False.

      Returns
      -------
      list of dict
        The stored heartbeat dicts inside the window, not copies; callers must
        treat them as read-only. An empty list when the node has no stored
        heartbeat history (for example a node known only from an oracle
        summary) or when its newest heartbeat is already outside the window.

      Raises
      ------
      ValueError
        When a stored ``RECEIVED_TIME`` is not in ``ct.HB.TIMESTAMP_FORMAT``
        (raised by ``parse_heartbeat_time``).
      KeyError
        When a heartbeat in the window has neither ``RECEIVED_TIME`` nor
        ``CURRENT_TIME``.

      Notes
      -----
      ``NETMON_MUTEX`` is held only to check that the node has a history and,
      inside ``get_box_heartbeats``, to copy the list of references; the walk
      and the parsing run outside the lock.

      Examples
      --------
      >>> hbs = self.__network_node_past_heartbeats_by_interval(addr=addr, minutes=3)
      >>> [hb[ct.HB.RECEIVED_TIME] for hb in hbs[:2]]
      ['2026-01-31 23:59:58.120443', '2026-01-31 23:59:48.118020']
      >>> self.__network_node_past_heartbeats_by_interval(addr="0xai_unknown")
      []
      """
      addr = self.__remove_address_prefix(addr)
      with self.log.managed_lock_resource(NETMON_MUTEX):
        has_direct_heartbeat = addr in self.__network_heartbeats
      if not has_direct_heartbeat:
        if debug_unavailable:
          self.P("`_network_node_past_heartbeats_by_interval`: ADDR '{}' not available".format(addr), color='r')
        return []
      
      if dt_now is None:
        dt_now = dt.now()
        
      lst_heartbeats = []
      box_heartbeats = self.get_box_heartbeats(addr, return_copy=False)
      for heartbeat in reversed(box_heartbeats):
        ts = heartbeat.get(ct.HB.RECEIVED_TIME)
        if ts is None:
          remote_time = heartbeat[ct.HB.CURRENT_TIME]
          remote_tz = heartbeat.get(ct.PAYLOAD_DATA.EE_TIMEZONE)
          ts = self.log.utc_to_local(remote_time, remote_utc=remote_tz, fmt=ct.HB.TIMESTAMP_FORMAT)
        else:
          # Fast fromisoformat parse instead of strptime: this walk re-parses every stored
          # timestamp on every status pass, and strptime made it 14-16 % of oracle interpreter time.
          ts = parse_heartbeat_time(ts)
        passed_minutes = (dt_now - ts).total_seconds() / 60.0
        if passed_minutes < 0 or passed_minutes > minutes:
          break
        lst_heartbeats.append(heartbeat)
      #endfor
      if not reverse_order:
        lst_heartbeats = list(reversed(lst_heartbeats))
      return lst_heartbeats

    def __network_node_last_heartbeat(
        self, addr,
        return_empty_dict=False,
        debug_unavailable=False,
        return_copy: bool = False
    ):
      __addr_no_prefix = self.__remove_address_prefix(addr) 
      with self.log.managed_lock_resource(NETMON_MUTEX):
        if __addr_no_prefix not in self.__network_heartbeats:
          msg = "`_network_node_last_heartbeat`: ADDR '{}' not available".format(addr)
          if not return_empty_dict:
            raise ValueError(msg)
          else:
            if debug_unavailable:
              self.P(msg, color='r')
            return {}
          #endif raise or return
        res = self.__network_heartbeats[__addr_no_prefix][-1]
      if return_copy:
        # Copy outside NETMON_MUTEX so a large public snapshot cannot block
        # heartbeat registration while deepcopy traverses nested payload data.
        res = deepcopy(res)
      return res

    def __network_node_last_valid_heartbeat(self, addr, minutes=3):
      past_heartbeats = self.__network_node_past_heartbeats_by_interval(addr=addr, minutes=minutes, )
      if len(past_heartbeats) == 0:
        return

      return past_heartbeats[0]

    def __convert_node_id_address(self, network_heartbeats):
      """
      Method to convert the database from the old format to the new format
      The old format was using the node_id as the key, and the new format uses the address as the key
      
      Parameters
      ----------
      network_heartbeats : dict
          The dictionary with the network heartbeats

      Returns
      -------
      dict
          The dictionary with the network heartbeats with the address as the key
      """
      new_network_heartbeats = {}
      needs_sorting = []

      for node_id, data in network_heartbeats.items():
        addr = data[-1].get(ct.HB.EE_ADDR)
        if addr is None:
          self.P(f"Node ID {node_id} has no address. Skipping...", color='r')
          continue
        if addr not in new_network_heartbeats:
          new_network_heartbeats[addr] = []
        else:
          self.P("WARNING: Found multiple node ids with the same address {}.".format(addr), color='r')
          needs_sorting.append(addr)
        new_network_heartbeats[addr].extend(data)
      # end for convert entries from node id to address

      for addr in needs_sorting:
        new_network_heartbeats[addr] = sorted(
          new_network_heartbeats[addr], 
          key=lambda x: x[ct.HB.CURRENT_TIME],
        )
      # end for sort required entries (one address, multiple node ids)
      return new_network_heartbeats

    def __looks_like_an_address(self, string):
      if not isinstance(string, str):
        return False
      if len(string) == 44:
        return True
      if len(string) != 49:
        return False
      if string[:5] == '0xai_':
        return True
      if string[:5] == 'aixp_':
        return True

      return False

    def __maybe_convert_node_id_address(self, network_heartbeats):
      """
      Method to convert the database from the old format to the new format
      The old format was using the node_id as the key, and the new format uses the address as the key
      
      As we cannot say for sure what is an address, we will use the heuristic that if the key doesn't 
      look like an address, we will convert it

      We cannot have a state where we save both the node_id and the address, so we will convert all the keys,
      as this conversion will happen one time only

      Parameters
      ----------
      network_heartbeats : dict
          The dictionary with the network heartbeats

      Returns
      -------
      dict
          The dictionary with the network heartbeats with the address as the key
      """
      if network_heartbeats is None:
        return {}
      if any([not self.__looks_like_an_address(key) for key in network_heartbeats.keys()]):
        self.P("WARNING: Found old format net_mon database. Converting to new format", color='r')
        self.log.save_pickle_to_data(network_heartbeats, 'network_heartbeats_old.pkl', subfolder_path=NETMON_DB_SUBFOLDER)
        return self.__convert_node_id_address(network_heartbeats)
      
      return network_heartbeats

  # "MACHINE_MEMORY" section (protected methods)
  if True:
    def __network_node_machine_memory(self, addr):
      hearbeat = self.__network_node_last_heartbeat(addr=addr)
      return hearbeat.get(ct.HB.MACHINE_MEMORY)
  #endif


  # "AVAILABLE_MEMORY" section (protected methods)
  if True:
    def __network_node_past_available_memory_by_number(self, addr, nr=1, norm=True):
      machine_mem = self.__network_node_machine_memory(addr=addr)
      lst_heartbeats = self.__network_node_past_hearbeats_by_number(addr=addr, nr=nr)
      lst = [h[ct.HB.AVAILABLE_MEMORY] / machine_mem if norm else h[ct.HB.AVAILABLE_MEMORY] for h in lst_heartbeats]
      return lst

    def __network_node_past_available_memory_by_interval(self, addr, minutes=60, norm=True, reverse_order=True):
      machine_mem = self.__network_node_machine_memory(addr=addr)
      lst_heartbeats = self.__network_node_past_heartbeats_by_interval(addr=addr, minutes=minutes, reverse_order=reverse_order)
      lst = [h[ct.HB.AVAILABLE_MEMORY] / machine_mem if norm else h[ct.HB.AVAILABLE_MEMORY] for h in lst_heartbeats]
      return lst

    def __network_node_last_available_memory(self, addr, norm=True):
      machine_mem = self.__network_node_machine_memory(addr=addr)
      hearbeat = self.__network_node_last_heartbeat(addr=addr)
      return hearbeat[ct.HB.AVAILABLE_MEMORY] / machine_mem if norm else hearbeat[ct.HB.AVAILABLE_MEMORY]
  #endif

  # "PROCESS_MEMORY" section (protected methods)
  if True:
    def __network_node_past_process_memory_by_number(self, addr, nr=1, norm=True):
      machine_mem = self.__network_node_machine_memory(addr=addr)
      lst_heartbeats = self.__network_node_past_hearbeats_by_number(addr=addr, nr=nr)
      lst = [h[ct.HB.PROCESS_MEMORY] / machine_mem if norm else h[ct.HB.PROCESS_MEMORY] for h in lst_heartbeats]
      return lst

    def __network_node_past_process_memory_by_interval(self, addr, minutes=60, norm=True):
      machine_mem = self.__network_node_machine_memory(addr=addr)
      lst_heartbeats = self.__network_node_past_heartbeats_by_interval(addr=addr, minutes=minutes)
      lst = [100*h[ct.HB.PROCESS_MEMORY] / machine_mem if norm else h[ct.HB.PROCESS_MEMORY] for h in lst_heartbeats]
      return lst

    def __network_node_last_process_memory(self, addr, norm=True):
      machine_mem = self.__network_node_machine_memory(addr=addr)
      hearbeat = self.__network_node_last_heartbeat(addr=addr)
      return hearbeat[ct.HB.PROCESS_MEMORY] / machine_mem if norm else hearbeat[ct.HB.PROCESS_MEMORY]
  #endif

  # "CPU_USED" section (protected methods)
  if True:
    def __network_node_past_cpu_used_by_number(self, addr, nr=1):
      lst_heartbeats = self.__network_node_past_hearbeats_by_number(addr=addr, nr=nr)
      lst = [h[ct.HB.CPU_USED] for h in lst_heartbeats]
      return lst
    
    def __get_timestamps(self, lst_heartbeats):
      timestamps = [h[ct.HB.CURRENT_TIME].split('.')[0] for h in lst_heartbeats]
      return timestamps

    def __network_node_past_cpu_used_by_interval(
      self, addr, minutes=60, dt_now=None, 
      return_timestamps=False, reverse_order=True
    ):
      lst_heartbeats = self.__network_node_past_heartbeats_by_interval(
        addr=addr, minutes=minutes, dt_now=dt_now, reverse_order=reverse_order
      )
      lst = [h[ct.HB.CPU_USED] for h in lst_heartbeats]
      if return_timestamps:
        timestamps = self.__get_timestamps(lst_heartbeats)
        return lst, timestamps
      else:
        return lst

    def __network_node_last_cpu_used(self, addr):
      hearbeat = self.__network_node_last_heartbeat(addr=addr)
      return hearbeat[ct.HB.CPU_USED]
          
  #endif

  # "GPUS" section (protected methods)
  if True:
    def __network_node_past_gpus_by_number(self, addr, nr=1):
      lst_heartbeats = self.__network_node_past_hearbeats_by_number(addr=addr, nr=nr)
      lst = [h[ct.HB.GPUS] for h in lst_heartbeats]
      for i in range(len(lst)):
        if isinstance(lst[i], str):
          lst[i] = {}
      return lst

    def __network_node_past_gpus_by_interval(
      self, addr, minutes=60, dt_now=None, 
      return_timestamps=False, reverse_order=True
    ):
      lst_heartbeats = self.__network_node_past_heartbeats_by_interval(
        addr=addr, minutes=minutes, dt_now=dt_now, reverse_order=reverse_order,
      )
      lst = [h[ct.HB.GPUS] for h in lst_heartbeats]
      for i in range(len(lst)):
        if isinstance(lst[i], str):
          lst[i] = {}
      if return_timestamps:
        timestamps = self.__get_timestamps(lst_heartbeats)
        return lst, timestamps
      else:
        return lst

    def __network_node_last_gpus(self, addr):
      hearbeat = self.__network_node_last_heartbeat(addr=addr)
      gpus = hearbeat.get(ct.HB.GPUS, "N/A")
      if isinstance(gpus, str):
        gpus = []
      return gpus
  #endif

  # "UPTIME" section (protected methods)
  if True:
    def __network_node_uptime(self, addr, as_minutes=True):
      hearbeat = self.__network_node_last_heartbeat(addr=addr)
      result = hearbeat[ct.HB.UPTIME]
      if as_minutes:
        result = result / 60
      return result
  #endif

  # "DEVICE_STATUS" section (protected methods)
  if True:
    def __network_node_past_device_status_by_number(self, addr, nr=1):
      lst_heartbeats = self.__network_node_past_hearbeats_by_number(addr=addr, nr=nr)
      lst = [h[ct.HB.DEVICE_STATUS] for h in lst_heartbeats]
      return lst

    def __network_node_past_device_status_by_interval(self, addr, minutes=60):
      lst_heartbeats = self.__network_node_past_heartbeats_by_interval(addr=addr, minutes=minutes)
      lst = [h[ct.HB.DEVICE_STATUS] for h in lst_heartbeats]
      return lst

    def __network_node_last_device_status(self, addr):
      hearbeat = self.__network_node_last_heartbeat(addr=addr, return_empty_dict=True)      
      return hearbeat.get(ct.HB.DEVICE_STATUS, "UNKNOWN")
  #endif

  # "ACTIVE_PLUGINS" section (protected methods)
  if True:
    def __network_node_past_active_plugins_by_number(self, addr, nr=1):
      lst_heartbeats = self.__network_node_past_hearbeats_by_number(addr=addr, nr=nr)
      lst = [h[ct.HB.ACTIVE_PLUGINS] for h in lst_heartbeats]
      return lst

    def __network_node_past_active_plugins_by_interval(self, addr, minutes=60):
      lst_heartbeats = self.__network_node_past_heartbeats_by_interval(addr=addr, minutes=minutes)
      lst = [h[ct.HB.ACTIVE_PLUGINS] for h in lst_heartbeats]
      return lst

    def __network_node_last_active_plugins(self, addr):
      hearbeat = self.__network_node_last_heartbeat(addr=addr)
      return hearbeat[ct.HB.ACTIVE_PLUGINS]
  #endif

  # "TOTAL_DISK" section (protected methods)
  if True:
    def __network_node_total_disk(self, addr):
      hearbeat = self.__network_node_last_heartbeat(addr=addr)
      return hearbeat.get(ct.HB.TOTAL_DISK, -1)
  #endif

  # "AVAILABLE_DISK" section (protected methods)
  if True:
    def __network_node_past_available_disk_by_number(self, addr, nr=1, norm=True):
      total_disk = self.__network_node_total_disk(addr=addr)
      lst_heartbeats = self.__network_node_past_hearbeats_by_number(addr=addr, nr=nr)
      lst = [h[ct.HB.AVAILABLE_DISK] / total_disk if norm else h[ct.HB.AVAILABLE_DISK] for h in lst_heartbeats]
      return lst

    def __network_node_past_available_disk_by_interval(self, addr, minutes=60, norm=True):
      total_disk = self.__network_node_total_disk(addr=addr)
      lst_heartbeats = self.__network_node_past_heartbeats_by_interval(addr=addr, minutes=minutes)
      lst = [h[ct.HB.AVAILABLE_DISK] / total_disk if norm else h[ct.HB.AVAILABLE_DISK] for h in lst_heartbeats]
      return lst

    def __network_node_last_available_disk(self, addr, norm=True):
      total_disk = self.__network_node_total_disk(addr=addr)
      hearbeat = self.__network_node_last_heartbeat(addr=addr)
      avail_size = hearbeat.get(ct.HB.AVAILABLE_DISK, 0)
      return avail_size / total_disk if norm else avail_size
  #endif

  # "SERVING_PIDS" section (protected methods)
  if True:
    def __network_node_past_serving_pids_by_number(self, addr, nr=1):
      lst_heartbeats = self.__network_node_past_hearbeats_by_number(addr=addr, nr=nr)
      lst = [h[ct.HB.SERVING_PIDS] for h in lst_heartbeats]
      return lst

    def __network_node_past_serving_pids_by_interval(self, addr, minutes=60):
      lst_heartbeats = self.__network_node_past_heartbeats_by_interval(addr=addr, minutes=minutes)
      lst = [h[ct.HB.SERVING_PIDS] for h in lst_heartbeats]
      return lst

    def __network_node_last_serving_pids(self, addr):
      hearbeat = self.__network_node_last_heartbeat(addr=addr)
      return hearbeat[ct.HB.SERVING_PIDS]
  #endif

  # "LOOPS_TIMINGS" section (protected methods)
  if True:
    def __network_node_past_loops_timings_by_number(self, addr, nr=1):
      lst_heartbeats = self.__network_node_past_hearbeats_by_number(addr=addr, nr=nr)
      lst = [h[ct.HB.LOOPS_TIMINGS] for h in lst_heartbeats]
      return lst

    def __network_node_past_loops_timings_by_interval(self, addr, minutes=60):
      lst_heartbeats = self.__network_node_past_heartbeats_by_interval(addr=addr, minutes=minutes)
      lst = [h[ct.HB.LOOPS_TIMINGS] for h in lst_heartbeats]
      return lst

    def __network_node_last_loops_timings(self, addr):
      hearbeat = self.__network_node_last_heartbeat(addr=addr)
      return hearbeat[ct.HB.LOOPS_TIMINGS]
  #endif

  # "DEFAULT_CUDA" section (protected methods)
  if True:
    def __network_node_default_cuda(self, addr, as_int=True):
      hearbeat = self.__network_node_last_heartbeat(addr=addr)
      if ct.HB.DEFAULT_CUDA not in hearbeat:        
        alias = self.network_node_eeid(addr)
        fn = self.log.save_output_json(
          data_json=hearbeat, 
          fname=f"{self.log.time_to_str()}_{alias}_{self.__remove_address_prefix(addr)}_heartbeat.json", 
        )
        self.P(f"Node {addr} does not have a default CUDA device set in hb. Hb saved in {fn}", color='error')
        return None
      default_cuda = hearbeat[ct.HB.DEFAULT_CUDA]
      if as_int:
        if ':' not in default_cuda:
          return
        default_cuda = int(default_cuda.split(':')[1])

      return default_cuda
  #endif
  
    

  # PUBLIC METHODS SECTION
  if True:    
    
    
    
    def network_node_total_cpu_cores(self, addr):
      """
      Returns the number of CPU cores of the node.
      """
      summary_value = self.__network_node_summary_value_for_display(
        addr=addr, key="total_cpu_cores",
      )
      if summary_value is SUMMARY_FIELD_MISSING:
        return None
      if summary_value is not SUMMARY_NOT_SELECTED:
        return _safe_float(summary_value)
      hearbeat = self.__network_node_last_heartbeat(addr=addr)
      return hearbeat.get(ct.HB.CPU_NR_CORES)
    
    
    def network_node_avail_cpu_cores(self, addr):
      """
      Returns the number of available CPU cores of the node.
      The available cores are computed as the total cores weighted by the CPU usage
      in the last heartbeat.
      """
      summary_value = self.__network_node_summary_value_for_display(
        addr=addr, key="avail_cpu_cores",
      )
      if summary_value is SUMMARY_FIELD_MISSING:
        return None
      if summary_value is not SUMMARY_NOT_SELECTED:
        return _safe_float(summary_value)
      hearbeat = self.__network_node_last_heartbeat(addr=addr)
      cpu_used = hearbeat.get(ct.HB.CPU_USED, 0)
      known_cores = self.network_node_total_cpu_cores(addr=addr)
      if known_cores is None:
        return None
      avail_cores = (1 - cpu_used / 100) * known_cores
      return avail_cores


    def network_node_get_cpu_avail_cores(
      self, addr, minutes=60, dt_now=None, 
      reverse_order=True
    ):
      """
      Returns the available cores for a node.
      The available cores are computed as the total cores weighted by the CPU usage
      in the last period.
      """
      summary_value = self.__network_node_summary_value_for_display(
        addr=addr, key="avg_avail_cpu_cores",
      )
      if summary_value is SUMMARY_FIELD_MISSING:
        summary_value = self.__network_node_summary_value_for_display(
          addr=addr, key="avail_cpu_cores",
        )
      if summary_value is SUMMARY_FIELD_MISSING:
        return None
      if summary_value is not SUMMARY_NOT_SELECTED:
        return _safe_float(summary_value)
      lst_cpu_interval = self.__network_node_past_cpu_used_by_interval(
        addr=addr, minutes=minutes, dt_now=dt_now, reverse_order=reverse_order
      )
      avail_cores = 0
      if lst_cpu_interval:
        cpu_mean = round(np.mean(lst_cpu_interval), 2) / 100
        hearbeat = self.__network_node_last_heartbeat(addr=addr)
        known_cores = hearbeat.get(ct.HB.CPU_NR_CORES, 1)
        avail_cores = (1 - cpu_mean) * known_cores
      return avail_cores
    
    
    def network_node_average_avail_cpu_cores(self, addr):
      """
      Returns the average available CPU cores for a node in the last hour.
      The available cores are computed as the total cores weighted by the CPU usage
      """
      return self.network_node_get_cpu_avail_cores(
        addr=addr, minutes=60, dt_now=None, reverse_order=True
      )

    
    def network_node_last_comm_info(self, addr):
      """
        "COMMS" : {
          "IN_KB": value /-1 if not available
          "OUT_KB" : value /-1 if not available
          "HB" : {
              "ERR" : "Never" / "2020-01-01 00:00:00"
              "MSG" : "OK" / "Connection timeout ..."
              "IN_KB" : value /-1 if not available
              "OUT_KB" : value /-1 if not available
              "FAILS" : value - 0 is best :)
            }
          "PAYL" ...
          "CMD"  ...
          "NTIF" ...
        }
      """
      dct_comms = {}    
      hb = self.__network_node_last_heartbeat(addr=addr, return_empty_dict=True)
      dct_comms[ct.HB.COMM_INFO.IN_KB] = round(hb.get(ct.HB.COMM_INFO.IN_KB, -1), 3)
      dct_comms[ct.HB.COMM_INFO.OUT_KB] = round(hb.get(ct.HB.COMM_INFO.OUT_KB, -1), 3)
      dct_stats = hb.get(ct.HB.COMM_STATS, {})
      mapping = {
        ct.COMMS.COMMUNICATION_HEARTBEATS : "HB",
        ct.COMMS.COMMUNICATION_DEFAULT : "PAYL",
        ct.COMMS.COMMUNICATION_COMMAND_AND_CONTROL : "CMD",
        ct.COMMS.COMMUNICATION_NOTIFICATIONS : "NTIF",
      }
      for k,v in dct_stats.items():
        if k not in mapping:
          # we ignore the local communicator stats
          continue
        report = mapping[k]
        remote_error_time = v.get("ERRTM", None)
        local_error_time = remote_error_time
        if isinstance(remote_error_time, str):
          remote_tz = hb.get(ct.PAYLOAD_DATA.EE_TIMEZONE)
          local_error_time = self.log.utc_to_local(
            remote_error_time, 
            remote_utc=remote_tz, 
            fmt=ct.HB.TIMESTAMP_FORMAT_SHORT,
            as_string=True,
          )
        dct_comms[report] = {
          "ERR"     : local_error_time or "Never",
          "MSG"     : str(v.get("ERROR", None) or "OK"),
          "FAILS"   : v.get("FAILS", 0),
          ct.HB.COMM_INFO.IN_KB : v.get(ct.HB.COMM_INFO.IN_KB, -1),
          ct.HB.COMM_INFO.OUT_KB : v.get(ct.HB.COMM_INFO.OUT_KB, -1),
        }
      return dct_comms
      
    
    def network_node_info_available(self, addr):
      _addr_no_prefix = self.__remove_address_prefix(addr)
      if self.__network_has_direct_node(_addr_no_prefix):
        return True
      return self.__network_node_summary_entry(addr=_addr_no_prefix) is not None
    
    
    def network_node_last_heartbeat(self, addr):
      return self.__network_node_last_heartbeat(addr=addr, return_empty_dict=True, return_copy=True)
    
    
    def register_node_pipelines(self, addr, pipelines, plugins_statuses=None, verbose=False):
      with self.log.managed_lock_resource(NETMON_MUTEX):
        self.__register_node_pipelines(addr, pipelines, plugins_statuses=plugins_statuses, verbose=verbose)
        self.__registered_direct_pipelines += 1
      return
    
    def get_hb_vs_direct_pipeline_sources(self):
      return self.__registered_hb_pipelines, self.__registered_direct_pipelines


    def network_node_supports_exact_container_memory(self, addr):
      """Check a recent authenticated observation of the worker's integer Docker memory parser.

      Parameters
      ----------
      addr : str
        Direct worker address.

      Returns
      -------
      bool
        Whether its latest heartbeat confirms the exact parser within one minute.

      Examples
      --------
      >>> monitor.network_node_supports_exact_container_memory("worker")  # doctest: +SKIP
      False
      """
      heartbeat = self.__network_node_last_heartbeat(addr=addr, return_empty_dict=True)  # Direct history only.
      observed = heartbeat.get(EXACT_MEMORY_AT)
      return type(observed) is int and 0 <= time() - observed <= 60  # Reject both delayed and future frames.

    def request_capacity_observation(self, addr):
      """Request signed observations for one worker during a local control operation.

      Parameters
      ----------
      addr : str
        Direct worker identity in the deployment plan.

      Returns
      -------
      None

      Examples
      --------
      >>> monitor.request_capacity_observation("worker")  # doctest: +SKIP
      """
      now = monotonic()
      key = self.__remove_address_prefix(addr)
      if self.__capacity_requests.get(key, 0) > now + 30:
        return  # Repeated coordinator polls renew the interest at most twice a minute.
      with self.log.managed_lock_resource(NETMON_MUTEX):
        self.__capacity_requests = {k: end for k, end in self.__capacity_requests.items() if end > now}
        self.__capacity_requests[key] = now + 60

    def capacity_observation_requested(self, addr):
      """Check whether this sender currently needs signature verification for capacity.

      Parameters
      ----------
      addr : str
        Sender named by the heartbeat envelope.

      Returns
      -------
      bool
        Whether a local operation still needs signed evidence from this worker.

      Examples
      --------
      >>> monitor.capacity_observation_requested(None)  # doctest: +SKIP
      False
      """
      return (isinstance(addr, str) and self.__capacity_requests.get(self.__remove_address_prefix(addr), 0)
              > monotonic())

    def register_heartbeat(self, addr, data, exact_memory_at=None, capacity_received_at=None):
      epoch_data = self.__register_heartbeat(addr, data, update_received_time=True, exact_memory_at=exact_memory_at,
                                             capacity_received_at=capacity_received_at)
      if epoch_data is not None:
        # Epochs must observe the same decoded heartbeat view that netmon stores;
        # the compressed MQTT envelope may not carry every canonical HB field.
        self.epoch_manager.register_data(addr, epoch_data)
      return

    def register_local_heartbeat(self, addr, data):
      """
      Register this node's own heartbeat for local status and epoch accounting.

      Parameters
      ----------
      addr : str
        Claimed address for the local heartbeat.
      data : dict
        Locally generated heartbeat payload before transport metadata is added.

      Notes
      -----
      This path is limited to non-supervisors that skip CTRL heartbeat receive.
      It validates the owner address before mutating state and delegates epoch
      accounting to the owner-only EpochsManager path.
      """
      if self.__is_supervisor_node:
        return
      if not isinstance(addr, str) or not isinstance(data, dict):
        self.P("Ignoring malformed local heartbeat registration.", color="r")
        return

      epoch_data = self.__register_heartbeat(
        addr,
        data,
        update_received_time=True,
        local_timezone=self.log.utc_offset,
        local_owner_only=True,
      )
      if epoch_data is not None:
        self.epoch_manager.register_local_self_data(epoch_data)
      return

    def register_network_status_snapshot(
      self,
      reporter_addr,
      current_network,
      reporter_is_authorized=False,
      received_at=None,
      full_coverage=False,
    ):
      """
      Register an authorized NET_MON_01 CURRENT_NETWORK snapshot.

      Summary snapshots are stored outside heartbeat history. They let nodes
      that do not consume every heartbeat still answer status/display questions,
      without fabricating heartbeats or epoch availability evidence.
      """
      if not self.network_summary_status_enabled:
        return 0
      if not reporter_is_authorized:
        return 0
      if not isinstance(current_network, dict):
        return 0
      if received_at is None:
        received_at = dt.now()

      reporter_no_prefix = self.__remove_summary_address_prefix(reporter_addr)
      if not reporter_no_prefix:
        return 0
      registered = 0
      # Use monotonic arrival order for inexpensive incremental eviction, including replayed packets.
      ttl = self.network_summary_ttl_seconds
      with self.log.managed_lock_resource(NETMON_MUTEX):
        arrival = monotonic()
        while self.__summary_keys:
          oldest_key, (old_eth, last_arrival) = next(iter(self.__summary_keys.items()))
          if arrival - last_arrival <= ttl:
            break
          self.__summary_keys.popitem(last=False)
          if old_eth is not None:
            self.__summary_nodes_by_eth.pop(old_eth, None)
        for _, node_info in current_network.items():
          if not isinstance(node_info, dict):
            continue
          node_addr = node_info.get(ct.PAYLOAD_DATA.NETMON_ADDRESS) or node_info.get("address")
          if node_addr is None:
            continue
          node_no_prefix = self.__remove_summary_address_prefix(node_addr)
          if not node_no_prefix:
            continue
          node_snapshot = deepcopy(node_info)
          node_snapshot[ct.PAYLOAD_DATA.NETMON_ADDRESS] = self._add_address_prefix(node_no_prefix)
          # The SDK encodes a compressed 33-byte public key as 44 URL-safe characters.
          # Reject alternate text encodings before caching the registry identity.
          if re.fullmatch(r"[A-Za-z0-9_-]{44}", node_no_prefix):
            if node_no_prefix in self.__summary_keys:
              eth_addr, _ = self.__summary_keys.pop(node_no_prefix)
            else:
              try:
                eth_addr = self.node_address_to_eth_address(node_snapshot[ct.PAYLOAD_DATA.NETMON_ADDRESS]).lower()
              except (ValueError, TypeError, AttributeError):
                # An invalid point affects only this row and is cached for repeated reports.
                eth_addr = None
            self.__summary_keys[node_no_prefix] = (eth_addr, arrival)
            if eth_addr is not None:
              self.__summary_nodes_by_eth[eth_addr] = node_no_prefix
          if node_no_prefix not in self.__network_summary_statuses:
            self.__network_summary_statuses[node_no_prefix] = {}
          self.__network_summary_statuses[node_no_prefix][reporter_no_prefix] = {
            "node": node_snapshot,
            "reporter": reporter_no_prefix,
            "received_at": received_at,
            "full_coverage": bool(full_coverage),
          }
          registered += 1
      return registered

    def resolve_summary_oracles(self, registered, dt_now=None):
      """Resolve registry identities from fresh, authorized NetMon reports.

      The reverse index selects only requested keys. Summary evidence never enters epoch history.

      Parameters
      ----------
      registered : iterable of str
        Ethereum addresses returned by the protocol oracle registry.
      dt_now : datetime, optional
        Wall clock used for the existing summary freshness checks.

      Returns
      -------
      list of str
        Canonical internal addresses with a fresh reporter and node observation, in registry order.

      Examples
      --------
      >>> monitor.resolve_summary_oracles([])
      []
      """
      if not self.network_summary_status_enabled:
        return []
      dt_now = dt_now or dt.now()
      # Resolve under the same lock as report registration, then reuse NetMon's per-node freshness selection.
      with self.log.managed_lock_resource(NETMON_MUTEX):
        candidates = [self.__summary_nodes_by_eth.get(eth.lower()) for eth in registered]
      resolved = []
      for addr in candidates:
        if addr is None:
          continue
        entry = self.__network_node_summary_entry(addr, dt_now=dt_now)
        if entry is None or not isinstance(entry["node"].get(ct.PAYLOAD_DATA.NETMON_STATUS_KEY), str):
          continue
        age = self.__network_summary_effective_age_seconds(entry, dt_now=dt_now)
        if age is not None and age <= self.network_summary_ttl_seconds:
          # Use only the derived identity. Display aliases do not belong in the command authorization file.
          resolved.append(self._add_address_prefix(addr))
      return resolved

    def __network_has_direct_node(self, addr):
      addr = self.__remove_address_prefix(addr)
      with self.log.managed_lock_resource(NETMON_MUTEX):
        return addr in self.__network_heartbeats

    def __network_summary_nodes_list(self, dt_now=None):
      if not self.network_summary_status_enabled:
        return []
      if dt_now is None:
        dt_now = dt.now()
      with self.log.managed_lock_resource(NETMON_MUTEX):
        candidates = list(self.__network_summary_statuses.keys())
      return [
        addr for addr in candidates
        if self.__network_node_summary_entry(addr=addr, dt_now=dt_now) is not None
      ]

    def __network_node_summary_entry(self, addr, dt_now=None):
      if not self.network_summary_status_enabled:
        return None
      if dt_now is None:
        dt_now = dt.now()
      addr = self.__remove_address_prefix(addr)
      with self.log.managed_lock_resource(NETMON_MUTEX):
        entries = list(self.__network_summary_statuses.get(addr, {}).values())
      if len(entries) == 0:
        return None

      fresh_entries = []
      for entry in entries:
        received_at = entry["received_at"]
        reporter_age = (dt_now - received_at).total_seconds()
        if math.isfinite(reporter_age) and 0 <= reporter_age <= self.network_summary_ttl_seconds:
          fresh_entries.append(entry)
      if len(fresh_entries) == 0:
        return None
      well_formed_entries = [
        entry for entry in fresh_entries
        if self.__network_summary_effective_age_seconds(entry, dt_now=dt_now) is not None
        and isinstance(entry["node"].get(ct.PAYLOAD_DATA.NETMON_STATUS_KEY), str)
      ]
      # Pick the freshest effective node view, not merely the newest reporter
      # packet. A newer oracle packet can already describe an almost-stale node,
      # so ranking by received_at would mask a fresher valid report.
      if len(well_formed_entries) > 0:
        return deepcopy(min(
          well_formed_entries,
          key=lambda item: (
            self.__network_summary_effective_age_seconds(item, dt_now=dt_now),
            -item["received_at"].timestamp(),
          )
        ))
      # If all reports are malformed, keep the newest one so status APIs still
      # expose a fail-closed LOST STATUS snapshot.
      return deepcopy(max(fresh_entries, key=lambda item: item["received_at"]))

    def __network_summary_node_age_seconds(self, summary_entry):
      try:
        if ct.PAYLOAD_DATA.NETMON_LAST_SEEN not in summary_entry["node"]:
          return None
        node_age = float(summary_entry["node"].get(ct.PAYLOAD_DATA.NETMON_LAST_SEEN))
      except Exception:
        # Malformed freshness must fail closed. Otherwise an authorized but
        # bad summary payload could turn an unknown peer into ONLINE.
        return None
      if not math.isfinite(node_age) or node_age < 0:
        return None
      return node_age

    def __network_summary_effective_age_seconds(self, summary_entry, dt_now=None):
      if dt_now is None:
        dt_now = dt.now()
      reporter_age = (dt_now - summary_entry["received_at"]).total_seconds()
      if not math.isfinite(reporter_age) or reporter_age < 0:
        return None
      node_age = self.__network_summary_node_age_seconds(summary_entry)
      if node_age is None:
        return None
      return max(0, node_age + reporter_age)

    def __network_summary_elapsed_seconds(self, summary_entry, dt_now=None):
      if dt_now is None:
        dt_now = dt.now()
      elapsed = self.__network_summary_effective_age_seconds(summary_entry, dt_now=dt_now)
      return 9999999999 if elapsed is None else elapsed

    def __network_summary_simple_status(
      self,
      summary_entry,
      dt_now=None,
      max_last_seen_seconds=60,
    ):
      elapsed = self.__network_summary_elapsed_seconds(summary_entry, dt_now=dt_now)
      if elapsed > max_last_seen_seconds:
        return "LOST STATUS"
      status = summary_entry["node"].get(ct.PAYLOAD_DATA.NETMON_STATUS_KEY, "LOST STATUS")
      return status if isinstance(status, str) else "LOST STATUS"

    def __network_node_direct_last_seen_seconds(self, addr, dt_now=None):
      hb = self.__network_node_last_heartbeat(addr=addr, return_empty_dict=True)
      if len(hb) == 0:
        return None
      ts = hb.get(ct.HB.RECEIVED_TIME)
      tz = self.log.timezone
      if ts is None:
        ts = hb.get(ct.PAYLOAD_DATA.EE_TIMESTAMP)
        tz = hb.get(ct.PAYLOAD_DATA.EE_TIMEZONE)
      if ts is None:
        return None
      try:
        dt_remote_to_local = self.log.utc_to_local(ts, tz, fmt=ct.HB.TIMESTAMP_FORMAT)
      except Exception:
        return None
      if dt_now is None:
        dt_now = dt.now()
      return dt_now.timestamp() - dt_remote_to_local.timestamp()

    def __network_node_summary_entry_for_status(self, addr, dt_now=None):
      summary = self.__network_node_summary_entry(addr=addr, dt_now=dt_now)
      if summary is None:
        return None
      if not self.__network_has_direct_node(addr):
        return summary
      direct_last_seen = self.__network_node_direct_last_seen_seconds(addr=addr, dt_now=dt_now)
      if direct_last_seen is None or direct_last_seen > 60:
        # Stale persisted heartbeat DB entries must not mask fresh oracle status
        # snapshots during rollout. The summary still stays out of history/epoch
        # evidence; this only selects the status/display source.
        return summary
      return None

    def __network_node_summary_node_for_display(self, addr, dt_now=None):
      summary = self.__network_node_summary_entry_for_status(addr=addr, dt_now=dt_now)
      if summary is None:
        return None
      return summary["node"]

    def __network_node_summary_value_for_display(
      self,
      addr,
      key,
      default=SUMMARY_NOT_SELECTED,
      missing_default=SUMMARY_FIELD_MISSING,
      dt_now=None,
    ):
      summary_node = self.__network_node_summary_node_for_display(addr=addr, dt_now=dt_now)
      if summary_node is None:
        return default
      if key in summary_node:
        return deepcopy(summary_node.get(key))
      return missing_default

    def __network_node_summary_status(self, addr, dt_now=None, summary_entry=None):
      entry = summary_entry or self.__network_node_summary_entry(addr=addr, dt_now=dt_now)
      if entry is None:
        return None
      node = entry["node"]
      # NET_MON_01 summaries are current-status snapshots. Keep only the compact
      # status/control fields that NetMon owns here; pipeline/config/plugin
      # payloads remain exclusively owned by the NET_CONFIG_MONITOR cache APIs.
      allowed_summary_keys = {
        ct.PAYLOAD_DATA.NETMON_ADDRESS,
        ct.PAYLOAD_DATA.NETMON_EEID,
        ct.PAYLOAD_DATA.NETMON_STATUS_KEY,
        ct.PAYLOAD_DATA.NETMON_LAST_SEEN,
        ct.PAYLOAD_DATA.NETMON_IS_SUPERVISOR,
        ct.PAYLOAD_DATA.NETMON_NODE_VERSION,
        ct.PAYLOAD_DATA.NETMON_NODE_R1FS_ID,
        ct.PAYLOAD_DATA.NETMON_NODE_R1FS_ONLINE,
        ct.PAYLOAD_DATA.NETMON_NODE_R1FS_RELAY,
        ct.PAYLOAD_DATA.NETMON_NODE_COMM_RELAY,
        ct.PAYLOAD_DATA.NETMON_NODE_SECURED,
        ct.PAYLOAD_DATA.NETMON_WHITELIST,
        "address",
        "eth_address",
        "eeid",
        "working",
        "version",
        "py_ver",
        "last_remote_time",
        "deployment",
        "node_tz",
        "node_utc",
        "r1fs_id",
        "r1fs_online",
        "r1fs_relay",
        "comm_relay",
        "main_loop_avg_time",
        "main_loop_freq",
        "total_cpu_cores",
        "avail_cpu_cores",
        "avg_avail_cpu_cores",
        "cpu_used",
        "total_mem",
        "avail_mem",
        "avail_mem_prc",
        "total_disk",
        "avail_disk",
        "avail_disk_prc",
        "has_did",
        "tags",
      }
      status = {
        key: deepcopy(value)
        for key, value in node.items()
        if key in allowed_summary_keys
      }
      addr_no_prefix = self.__remove_address_prefix(addr)
      elapsed = self.__network_summary_elapsed_seconds(entry, dt_now=dt_now)
      status["address"] = self._add_address_prefix(addr_no_prefix)
      status.setdefault("eeid", node.get(ct.PAYLOAD_DATA.NETMON_EEID, MISSING_ID))
      status[ct.PAYLOAD_DATA.NETMON_STATUS_KEY] = self.__network_summary_simple_status(entry, dt_now=dt_now)
      status[ct.PAYLOAD_DATA.NETMON_LAST_SEEN] = round(elapsed, 2)
      status["netmon_data_source"] = "summary"
      status["netmon_reporter"] = entry["reporter"]
      status["netmon_report_received_at"] = entry["received_at"].strftime(ct.HB.TIMESTAMP_FORMAT)
      # Summary-only data is useful for display/routing freshness, but it must
      # not silently become resource-selection trust or consensus evidence.
      status["trusted"] = False
      status["trust"] = 0
      status["SCORE"] = 0
      summary_defaults = {
        # Unknown supervisor state must not become "normal worker". Callers
        # that target non-supervisor nodes need to fail closed on None.
        ct.PAYLOAD_DATA.NETMON_IS_SUPERVISOR: None,
        ct.PAYLOAD_DATA.NETMON_NODE_SECURED: False,
        ct.PAYLOAD_DATA.NETMON_WHITELIST: [],
        ct.PAYLOAD_DATA.NETMON_NODE_R1FS_ONLINE: None,
        "version": None,
        "py_ver": None,
        "last_remote_time": None,
        "deployment": None,
        "node_tz": None,
        "node_utc": None,
        "r1fs_id": None,
        "r1fs_relay": None,
        "comm_relay": "",
        "main_loop_avg_time": 1e10,
        "main_loop_freq": None,
        "total_cpu_cores": None,
        "avail_cpu_cores": None,
        "avg_avail_cpu_cores": None,
        "cpu_used": None,
        "total_mem": None,
        "avail_mem": None,
        "avail_mem_prc": None,
        "total_disk": None,
        "avail_disk": None,
        "avail_disk_prc": None,
        "has_did": False,
        "tags": [],
      }
      for key, value in summary_defaults.items():
        status.setdefault(key, deepcopy(value))
      if ct.PAYLOAD_DATA.NETMON_IS_SUPERVISOR in status:
        status[ct.PAYLOAD_DATA.NETMON_IS_SUPERVISOR] = _safe_summary_supervisor_bool(
          status.get(ct.PAYLOAD_DATA.NETMON_IS_SUPERVISOR),
          default=None,
        )
      if ct.PAYLOAD_DATA.NETMON_NODE_SECURED in status:
        status[ct.PAYLOAD_DATA.NETMON_NODE_SECURED] = _safe_bool(
          status.get(ct.PAYLOAD_DATA.NETMON_NODE_SECURED),
          default=False,
        )
      if ct.PAYLOAD_DATA.NETMON_NODE_R1FS_ONLINE in status:
        r1fs_online = status.get(ct.PAYLOAD_DATA.NETMON_NODE_R1FS_ONLINE)
        status[ct.PAYLOAD_DATA.NETMON_NODE_R1FS_ONLINE] = (
          None if r1fs_online is None else _safe_bool(r1fs_online, default=False)
        )
      if "has_did" in status:
        status["has_did"] = _safe_bool(status.get("has_did"), default=False)
      if "tags" in status:
        status["tags"] = _safe_str_list(status.get("tags"))
      if ct.PAYLOAD_DATA.NETMON_WHITELIST in status:
        status[ct.PAYLOAD_DATA.NETMON_WHITELIST] = _safe_str_list(
          status.get(ct.PAYLOAD_DATA.NETMON_WHITELIST)
        )
      numeric_defaults = {
        "main_loop_avg_time": 1e10,
      }
      for key in (
        "main_loop_avg_time",
        "main_loop_freq",
        "total_cpu_cores",
        "avail_cpu_cores",
        "avg_avail_cpu_cores",
        "cpu_used",
        "total_mem",
        "avail_mem",
        "avail_mem_prc",
        "total_disk",
        "avail_disk",
        "avail_disk_prc",
      ):
        if key in status:
          status[key] = _safe_float(status.get(key), default=numeric_defaults.get(key))
      return status
        
    def _report_node_status_error(self, addr, exc):
      """Report one failed status reader per minute.

      The address and exception class identify the reader without logging heartbeat contents.

      Parameters
      ----------
      addr : str
        Node whose telemetry could not be read.
      exc : Exception
        Failure reported by the reader.

      Returns
      -------
      None

      Examples
      --------
      >>> monitor._report_node_status_error(addr, ValueError())  # doctest: +SKIP
      """
      now = monotonic()  # A wall-clock correction must not reset the logging interval.
      if now >= self.__next_status_error_log:
        self.__next_status_error_log = now + 60
        self.P(f"Unavailable node status for {addr} ({type(exc).__name__})", color='y')

    def network_nodes_status(self, unavailable=None):
      """Collect complete status rows from the current node list.

      A failed telemetry reader omits only its node from this pass.

      Parameters
      ----------
      unavailable : list, optional
        Receive the addresses omitted so a supervisor can evaluate liveness independently.

      Returns
      -------
      dict
        Complete usable rows keyed by node address without its prefix.

      Examples
      --------
      >>> rows = monitor.network_nodes_status()  # doctest: +SKIP
      """
      rows = {}
      for addr in self.__network_nodes_list():
        try:
          rows[addr] = self.network_node_status(addr=addr)  # Only a complete row can advertise capacity.
        except Exception as exc:
          if unavailable is not None:
            unavailable.append(addr)  # The omitted address carries no resource or placement evidence.
          self._report_node_status_error(addr, exc)  # Leave the node eligible for the next refresh.
      return rows

    def network_known_nodes(self):
      """
      Return a dict with the known nodes and their last timestamp and pipeline config
      The addresses are without the prefix
      """
      with self.log.managed_lock_resource(NETMON_MUTEX):
        snapshot = {
          addr: dict(node_info)
          for addr, node_info in self.__nodes_pipelines.items()
        }
      return deepcopy(snapshot)

    def network_known_configs(self):
      with self.log.managed_lock_resource(NETMON_MUTEX):
        snapshot = {
          addr: node_info[NetMonCt.PIPELINES]
          for addr, node_info in self.__nodes_pipelines.items()
          if NetMonCt.PIPELINES in node_info
        }
      return {
        addr: deepcopy(pipelines)
        for addr, pipelines in snapshot.items()
      }
    
    
    def network_node_main_loop(self, addr):
      summary_value = self.__network_node_summary_value_for_display(
        addr=addr, key="main_loop_avg_time",
      )
      if summary_value is SUMMARY_FIELD_MISSING:
        return 1e10
      if summary_value is not SUMMARY_NOT_SELECTED:
        return _safe_float(summary_value, default=1e10)
      try:
        dct_timings = self.__network_node_last_loops_timings(addr=addr)
      except:
        return 1e10
      return round(dct_timings['main_loop_avg_time'],4)
      
          
    def network_node_is_ok_loops_timings(self, addr, max_main_loop_timing=1):
      return self.network_node_main_loop(addr) <= max_main_loop_timing


    def network_node_is_ok_uptime(self, addr, min_uptime=60):
      uptime = self.__network_node_uptime(addr=addr)
      return uptime >= min_uptime


    def network_node_uptime(self, addr, as_str=True, allow_summary=False):
      """Read a node's last observed process uptime.

      Parameters
      ----------
      addr : str
        Reporting node address.
      as_str : bool
        Format uptime as hours, minutes and seconds.
      allow_summary : bool
        Also accept uptime from the fresh authorized summary selected for this node.

      Returns
      -------
      str or float or None
        Observed uptime, or None if the selected summary omits a valid uptime.

      Examples
      --------
      >>> monitor.network_node_uptime(node, as_str=False, allow_summary=True)
      120
      """
      if allow_summary:
        # NET_MON_01 sends elapsed_to_str() output. Only a fresh, authorized summary
        # selected ahead of direct observations can replace direct heartbeat evidence.
        value = self.__network_node_summary_value_for_display(addr, ct.PAYLOAD_DATA.NETMON_UPTIME)
        if value is not SUMMARY_NOT_SELECTED:
          match = re.fullmatch(r"([0-9]{1,9}):([0-5][0-9]):([0-5][0-9])", value) if isinstance(value, str) else None
          if match is None:
            return None
          hours, minutes, seconds = map(int, match.groups())
          return value if as_str else hours * 3600 + minutes * 60 + seconds
      uptime_sec = self.__network_node_uptime(addr=addr, as_minutes=False)
      if as_str:
        result = self.log.elapsed_to_str(uptime_sec)
      else:
        result = uptime_sec
      return result

    def network_node_total_disk(self, addr):
      """
      Returns the total disk of the node.
      """
      summary_value = self.__network_node_summary_value_for_display(
        addr=addr, key="total_disk",
      )
      if summary_value is SUMMARY_FIELD_MISSING:
        return None
      if summary_value is not SUMMARY_NOT_SELECTED:
        return _safe_float(summary_value)
      total_disk = self.__network_node_total_disk(addr=addr)
      return total_disk

    def network_node_available_disk(self, addr, norm=False):
      summary_key = "avail_disk_prc" if norm else "avail_disk"
      summary_value = self.__network_node_summary_value_for_display(
        addr=addr, key=summary_key,
      )
      if summary_value is SUMMARY_FIELD_MISSING:
        return None
      if summary_value is not SUMMARY_NOT_SELECTED:
        return _safe_float(summary_value)
      available_disk = self.__network_node_last_available_disk(addr=addr, norm=norm)
      return available_disk
    
    
    def network_node_avail_disk(self, addr, norm=False):
      """
      Returns the available disk of the node.
      If norm is True, returns the percentage of available disk.
      """
      return self.network_node_available_disk(addr=addr, norm=norm)
    


    def network_node_available_disk_prc(self, addr):
      summary_value = self.__network_node_summary_value_for_display(
        addr=addr, key="avail_disk_prc",
      )
      if summary_value is SUMMARY_FIELD_MISSING:
        return None
      if summary_value is not SUMMARY_NOT_SELECTED:
        return _safe_float(summary_value)
      prc_available_disk = self.__network_node_last_available_disk(addr=addr, norm=True)
      return prc_available_disk


    def network_node_is_ok_available_disk_prc(self, addr, min_prc_available=0.15):
      # can create other heuristics based on what happened on the last x minutes interval (using _network_node_past_available_disk_by_interval)
      prc_available_disk = self.network_node_available_disk_prc(addr=addr)
      return prc_available_disk is not None and prc_available_disk >= min_prc_available


    def network_node_is_ok_available_disk_size(self, addr, min_gb_available=50):
      # can create other heuristics based on what happened on the last x minutes interval (using _network_node_past_available_disk_by_interval)
      available_disk = self.network_node_available_disk(addr=addr)
      return available_disk is not None and available_disk >= min_gb_available


    def network_node_available_memory(self, addr, norm=False):
      summary_key = "avail_mem_prc" if norm else "avail_mem"
      summary_value = self.__network_node_summary_value_for_display(
        addr=addr, key=summary_key,
      )
      if summary_value is SUMMARY_FIELD_MISSING:
        return None
      if summary_value is not SUMMARY_NOT_SELECTED:
        return _safe_float(summary_value)
      available_mem = self.__network_node_last_available_memory(addr=addr, norm=norm)
      return available_mem


    def network_node_available_memory_prc(self, addr):
      summary_value = self.__network_node_summary_value_for_display(
        addr=addr, key="avail_mem_prc",
      )
      if summary_value is SUMMARY_FIELD_MISSING:
        return None
      if summary_value is not SUMMARY_NOT_SELECTED:
        return _safe_float(summary_value)
      prc_available_mem = self.__network_node_last_available_memory(addr=addr, norm=True)
      return prc_available_mem

    
    def network_node_total_mem(self, addr):
      """
      Returns the total memory of the node.
      """
      summary_value = self.__network_node_summary_value_for_display(
        addr=addr, key="total_mem",
      )
      if summary_value is SUMMARY_FIELD_MISSING:
        return None
      if summary_value is not SUMMARY_NOT_SELECTED:
        return _safe_float(summary_value)
      return self.__network_node_machine_memory(addr=addr)
    
    
    def network_node_avail_mem(self, addr, norm=False):
      """
      Returns the available memory of the node.
      If norm is True, returns the percentage of available memory.
      """
      return self.network_node_available_memory(addr=addr, norm=norm)
    

    def network_node_is_ok_available_memory_prc(self, addr, min_prc_available=0.20):
      # can create other heuristics based on what happened on the last x minutes interval (using _network_node_past_available_memory_by_interval)
      prc_available_mem = self.network_node_available_memory_prc(addr=addr)
      return prc_available_mem is not None and prc_available_mem >= min_prc_available

    def network_node_is_ok_available_memory_size(self, addr, min_gb_available=2):
      # can create other heuristics based on what happened on the last x minutes interval (using _network_node_past_available_memory_by_interval)
      available_mem = self.network_node_available_memory(addr=addr)
      return available_mem is not None and available_mem >= min_gb_available


    def network_node_is_ok_device_status(self, addr, dt_now=None):
      if self.__network_node_last_device_status(addr=addr) != ct.DEVICE_STATUS_ONLINE:
        return False

      if ct.DEVICE_STATUS_EXCEPTION in self.__network_node_past_device_status_by_interval(addr=addr, minutes=60):
        return False
      
      direct_last_seen = self.__network_node_direct_last_seen_seconds(addr=addr, dt_now=dt_now)
      if direct_last_seen is None or direct_last_seen > 60:
        return False

      return True

    def network_node_simple_status(self, addr, dt_now=None, last_exception_check_time_minutes=60):
      summary = self.__network_node_summary_entry_for_status(addr=addr, dt_now=dt_now)
      if summary is not None:
        return self.__network_summary_simple_status(summary, dt_now=dt_now)
      if not self.__network_has_direct_node(addr):
        return "LOST STATUS"

      # TODO: review this method wrt the timing of the last exception
      if ct.DEVICE_STATUS_EXCEPTION in self.__network_node_past_device_status_by_interval(addr=addr, minutes=last_exception_check_time_minutes):
        return "PAST-EXCEPTION"
      
      if self.network_node_last_seen(addr=addr, as_sec=True, dt_now=dt_now) > 60:
        return "LOST STATUS"

      last_status = self.__network_node_last_device_status(addr=addr)
      return last_status
    
    
    def network_node_is_online(self, addr, dt_now=None, allow_summary=False):
      if allow_summary:
        return self.network_node_simple_status(addr=addr, dt_now=dt_now) == ct.DEVICE_STATUS_ONLINE
      # Keep the default predicate direct-heartbeat-only. Many call sites use
      # this method for operational targeting or consensus-adjacent checks, and
      # summary snapshots are not heartbeat/epoch evidence.
      return self.network_node_is_ok_device_status(addr=addr, dt_now=dt_now)


    def network_node_is_online_for_control(self, addr, dt_now=None):
      """
      Soft liveness preflight for command/config routing.

      This may use fresh authorized NetMon summaries when normal nodes do not
      receive peer heartbeats. It must not be treated as heartbeat history,
      epoch data, or consensus evidence; outbound mutations still need their
      usual response/timeout handling.
      """
      return self.network_node_is_online(addr=addr, dt_now=dt_now, allow_summary=True)
    
    
    def network_node_py_ver(self, addr):
      summary_node = self.__network_node_summary_node_for_display(addr=addr)
      if summary_node is not None:
        return summary_node.get("py_ver")
      result = None
      hb = self.__network_node_last_heartbeat(addr, return_empty_dict=True)
      if isinstance(hb, dict):
        result = hb.get(ct.HB.PY_VER)
      if result is None:
        summary = self.__network_node_summary_entry(addr=addr)
        if summary is not None:
          result = summary["node"].get("py_ver")
      return result
    
    
    def network_node_r1fs_id(self, addr):
      summary_node = self.__network_node_summary_node_for_display(addr=addr)
      if summary_node is not None:
        return summary_node.get(ct.PAYLOAD_DATA.NETMON_NODE_R1FS_ID)
      result = None
      hb = self.__network_node_last_heartbeat(addr, return_empty_dict=True)
      if isinstance(hb, dict):
        result = hb.get(ct.HB.R1FS_ID)
      if result is None:
        summary = self.__network_node_summary_entry(addr=addr)
        if summary is not None:
          result = summary["node"].get(ct.PAYLOAD_DATA.NETMON_NODE_R1FS_ID)
      return result
    
    
    def network_node_r1fs_online(self, addr):
      summary_node = self.__network_node_summary_node_for_display(addr=addr)
      if summary_node is not None:
        value = summary_node.get(ct.PAYLOAD_DATA.NETMON_NODE_R1FS_ONLINE)
        return None if value is None else _safe_bool(value, default=False)
      result = None
      hb = self.__network_node_last_heartbeat(addr, return_empty_dict=True)
      if isinstance(hb, dict):
        result = hb.get(ct.HB.R1FS_ONLINE)
      if result is None:
        summary = self.__network_node_summary_entry(addr=addr)
        if summary is not None:
          result = summary["node"].get(ct.PAYLOAD_DATA.NETMON_NODE_R1FS_ONLINE)
      return result
    
    
    def network_node_r1fs_relay(self, addr):
      summary_node = self.__network_node_summary_node_for_display(addr=addr)
      if summary_node is not None:
        return summary_node.get(ct.PAYLOAD_DATA.NETMON_NODE_R1FS_RELAY)
      result = None
      hb = self.__network_node_last_heartbeat(addr, return_empty_dict=True)
      if isinstance(hb, dict):
        result = hb.get(ct.HB.R1FS_RELAY)
      if result is None:
        summary = self.__network_node_summary_entry(addr=addr)
        if summary is not None:
          result = summary["node"].get(ct.PAYLOAD_DATA.NETMON_NODE_R1FS_RELAY)
      return result
    
    
    def network_node_version(self, addr):
      summary_node = self.__network_node_summary_node_for_display(addr=addr)
      if summary_node is not None:
        return summary_node.get(ct.PAYLOAD_DATA.NETMON_NODE_VERSION)
      result = None
      hb = self.__network_node_last_heartbeat(addr, return_empty_dict=True)
      if isinstance(hb, dict):
        result = hb.get(ct.HB.VERSION)
      if result is None:
        summary = self.__network_node_summary_entry(addr=addr)
        if summary is not None:
          result = summary["node"].get(ct.PAYLOAD_DATA.NETMON_NODE_VERSION)
      return result

    
    def network_node_is_recent(self, addr, dt_now=None, max_recent_minutes=15):
      elapsed_seconds = self.network_node_last_seen(addr=addr, as_sec=True, dt_now=dt_now)
      mins = elapsed_seconds / 60
      recent = mins <= max_recent_minutes
      return recent


    def network_node_is_ok_cpu_used(self, addr, max_cpu_used=50):
      # can create other heuristics based on what happened on the last x minutes interval (using _network_node_past_cpu_used_by_interval)
      summary_value = self.__network_node_summary_value_for_display(
        addr=addr, key="cpu_used",
      )
      if summary_value is SUMMARY_FIELD_MISSING:
        return False
      if summary_value is not SUMMARY_NOT_SELECTED:
        summary_value = _safe_float(summary_value)
        if summary_value is None:
          return False
        return summary_value <= max_cpu_used
      return self.__network_node_last_cpu_used(addr=addr) <= max_cpu_used


    def network_node_is_available(self, addr):
      if not self.__network_has_direct_node(addr):
        return False
      ok_loops_timings = self.network_node_is_ok_loops_timings(addr=addr, max_main_loop_timing=5)
      ok_avail_disk = self.network_node_is_ok_available_disk_size(addr=addr, min_gb_available=5)
      ok_avail_mem = self.network_node_is_ok_available_memory_size(addr=addr)
      ok_cpu_used = self.network_node_is_ok_cpu_used(addr=addr, max_cpu_used=50)
      ok_device_status = self.network_node_is_ok_device_status(addr=addr)
      ok_uptime = self.network_node_is_ok_uptime(addr=addr, min_uptime=60)

      # TODO: add uptime back
      ok_node = ok_loops_timings and ok_avail_disk and ok_avail_mem and ok_cpu_used and ok_device_status # and ok_uptime
      return ok_node

    def network_node_is_accessible(self, addr):
      """
      Method to check if the remote node is accessible to the local node.
      Parameters
      ----------
      addr : str
          The address of the remote node

      Returns
      -------
      bool
          True if the remote node is accessible, False otherwise
      """
      norm_addr = self.__remove_address_prefix(addr)
      is_local = norm_addr == self.__remove_address_prefix(self.node_addr)
      if is_local:
        return True
      if not self.network_node_is_online(addr=addr):
        # Accessibility can be used by targeting paths, so stale direct
        # heartbeats must not borrow fresh summary display data or old cached
        # whitelist/security fields.
        return False
      hb = self.__network_node_last_heartbeat(addr=addr, return_empty_dict=True)
      whitelist = hb.get(ct.HB.EE_WHITELIST, [])
      if not isinstance(whitelist, list):
        whitelist = []
      node_addr = self.__remove_address_prefix(self.node_addr)
      whitelist = [
        self.__remove_address_prefix(allowed)
        for allowed in whitelist
        if isinstance(allowed, str)
      ]
      is_allowed = node_addr in whitelist
      is_unsecured = not hb.get(ct.HB.SECURED, False)
      return is_allowed or is_unsecured

    def network_node_gpu_capability(
        self, addr, device_id, min_gpu_used=20, max_gpu_used=90,
        min_prc_allocated_mem=20, max_prc_allocated_mem=90,
        min_gpu_mem_gb=4, max_gpu_mem_gb=30,
        show_warnings=False
    ):

      gpus = self.__network_node_last_gpus(addr=addr)
      dct_ret = {
        'WEIGHTED_CAPABILITY'       : 0, 
        'INDIVIDUAL_CAPABILITIES'   : {}, 
        'DEVICE_ID'                 : device_id,
        'NAME'                      : None,
      }

      if not isinstance(device_id, int):
        if show_warnings:
          self.P("Requested device_id '{}' in `network_node_gpu_capability` is not integer for e2:{}".format(device_id, addr), color='r')
        return dct_ret

      if device_id >= len(gpus):
        if show_warnings:
          self.P("Requested device_id '{}' in `network_node_gpu_capability` not available e2:{}".format(device_id, addr), color='r')
        return dct_ret

      dct_g = gpus[device_id]
      dct_ret['NAME'] = dct_g.get('NAME')

      # these default values for `get`s are meant to generate a 0 score for each monitorized parameter if they are not returned in the dictionary
      allocated_mem = dct_g.get('ALLOCATED_MEM', 1) or 1
      total_mem = dct_g.get('TOTAL_MEM', 1) or 1
      gpu_used = dct_g.get('GPU_USED', 100) or 100
      prc_allocated_mem = 100 * allocated_mem / total_mem

      capabilities = {
        'GPU_USED'      : {'SCORE': None, 'WEIGHT': 0.4, 'STR_VAL' : "{:.2f}%".format(gpu_used)},
        'GPU_MEM'       : {'SCORE': None, 'WEIGHT': 0.2, 'STR_VAL' : "{:.2f}GB".format(total_mem)},
        'ALLOCATED_MEM' : {'SCORE': None, 'WEIGHT': 0.4, 'STR_VAL' : "{:.2f}%".format(prc_allocated_mem)},
      }

      capabilities['ALLOCATED_MEM']['SCORE'] = round(exponential_score(
        left=min_prc_allocated_mem, right=max_prc_allocated_mem,
        val=prc_allocated_mem, right_is_better=False
      ), 2)
      capabilities['GPU_USED']['SCORE'] = round(exponential_score(
        left=min_gpu_used, right=max_gpu_used,
        val=gpu_used, right_is_better=False
      ), 2)
      capabilities['GPU_MEM']['SCORE'] = round(exponential_score(
        left=min_gpu_mem_gb, right=max_gpu_mem_gb,
        val=total_mem, right_is_better=True
      ), 2)
      dct_ret['INDIVIDUAL_CAPABILITIES'] = capabilities

      weighted_capability = 0
      for sw in capabilities.values():
        score = sw['SCORE']
        weight = sw['WEIGHT']

        if score == 0:
          # if any parameter has score 0, then it means something is wrong with the gpu, thus it can't be used
          return dct_ret

        weighted_capability += score * weight
      #endfor

      dct_ret['WEIGHTED_CAPABILITY'] = round(weighted_capability, 2)
      return dct_ret

    def network_node_default_gpu_capability(
        self, addr, min_gpu_used=20, max_gpu_used=90,
        min_prc_allocated_mem=20, max_prc_allocated_mem=90,
        min_gpu_mem_gb=4, max_gpu_mem_gb=30,
        show_warnings=False
    ):
      default_cuda = self.__network_node_default_cuda(addr=addr, as_int=True)
      dct_gpu_capability = self.network_node_gpu_capability(
        addr=addr, device_id=default_cuda,
        min_gpu_used=min_gpu_used,
        max_gpu_used=max_gpu_used,
        min_prc_allocated_mem=min_prc_allocated_mem,
        max_prc_allocated_mem=max_prc_allocated_mem,
        min_gpu_mem_gb=min_gpu_mem_gb,
        max_gpu_mem_gb=max_gpu_mem_gb,
        show_warnings=show_warnings
      )

      return dct_gpu_capability
    

    def network_node_gpus_capabilities(
        self, addr, min_gpu_used=20, max_gpu_used=90,
        min_prc_allocated_mem=20, max_prc_allocated_mem=90,
        min_gpu_mem_gb=8, max_gpu_mem_gb=30,
        show_warnings=False
    ):
      capabilities = []
      for device_id in range(len(self.__network_node_last_gpus(addr=addr))):
        dct_gpu_capability = self.network_node_gpu_capability(
          addr=addr, device_id=device_id,
          min_gpu_used=min_gpu_used,
          max_gpu_used=max_gpu_used,
          min_prc_allocated_mem=min_prc_allocated_mem,
          max_prc_allocated_mem=max_prc_allocated_mem,
          min_gpu_mem_gb=min_gpu_mem_gb,
          max_gpu_mem_gb=max_gpu_mem_gb,
          show_warnings=show_warnings
        )

        capabilities.append(dct_gpu_capability)
      # endfor

      return capabilities


    def network_top_n_avail_nodes(self, n, min_gpu_capability=10, verbose=1, permit_less=False):
      """
      This method will return the top n available nodes in the network based on their GPU capabilities.

      Parameters
      ----------
      n : int
          The number of nodes to return
          
      min_gpu_capability : int, optional
          The minimum GPU capability, by default 10
          
      verbose : int, optional
          show info, by default 1
          
      permit_less : bool, optional
          If True will return even below minimal capability, by default False

      Returns
      -------
      """
      ### TODO continous process (1 iter/s), `network_top_n_aval_nodes` just have to return the map, not to compute it every time.
      ### TODO nmon_reader (shared object) that reads and returns the map. Effective nmon will be thread (continous process)

      def log_nodes_details():
        self.P("Top {} available nodes search finished. There are {}/{} available nodes in the network.".format(
          n, len(lst_available_nodes), len(lst_nodes)
        ))

        if len(lst_tuples) > 0:
          str_log = "There are {}/{} nodes with GPU capabilities: (GPU_USED: {}->{} / ALLOCATED_MEM: {}->{} / GPU_MEM: {}->{})".format(
            len(lst_tuples), len(lst_available_nodes),
            min_gpu_used, max_gpu_used,
            min_prc_allocated_mem, max_prc_allocated_mem,
            min_gpu_mem_gb, max_gpu_mem_gb,
          )
          for name, score in lst_tuples:
            individual_capabilities = dct_individual_capabilities[name]
            details = " | ".join(["{}: {}".format(_k,_v) for _k,_v in individual_capabilities.items()])
            str_log += "\n * {}: {} (device_id: {}) (details: {})".format(name, score, dct_device_id[name], details)
          #endfor
          self.P(str_log)
        else:
          self.P("No available node with GPU capabilities.", color='y')
        return
      #enddef

      lst_nodes = self.__network_nodes_list()
      lst_available_nodes = list(filter(
        lambda _addr: self.network_node_is_available(addr=_addr),
        lst_nodes
      ))

      # filter the nodes that are not in the whitelist (working with no-prefix addresses only)
      lst_allowed_nodes = list(filter(
        lambda _addr:  self.__remove_address_prefix(self.node_addr) in self.network_node_whitelist(addr=_addr) or _addr == self.node_addr or not self.network_node_is_secured(addr=_addr),
        lst_available_nodes
      ))

      lst_capabilities = []
      dct_individual_capabilities = {}
      dct_device_id = {}
      min_gpu_used, max_gpu_used = 20, 90
      min_prc_allocated_mem, max_prc_allocated_mem = 20, 90
      min_gpu_mem_gb, max_gpu_mem_gb = 4, 40
      for _addr in lst_allowed_nodes:
        dct_gpu_capability = self.network_node_default_gpu_capability(
          addr=_addr,
          min_gpu_used=min_gpu_used, max_gpu_used=max_gpu_used,
          min_prc_allocated_mem=min_prc_allocated_mem, max_prc_allocated_mem=max_prc_allocated_mem,
          min_gpu_mem_gb=min_gpu_mem_gb, max_gpu_mem_gb=max_gpu_mem_gb,
        )

        lst_capabilities.append(dct_gpu_capability['WEIGHTED_CAPABILITY'])
        dct_individual_capabilities[_addr] = dct_gpu_capability['INDIVIDUAL_CAPABILITIES']
        dct_device_id[_addr] = dct_gpu_capability['DEVICE_ID']
      #endfor

      np_capabilities_ranking = np.argsort(lst_capabilities)[::-1]

      np_nodes_sorted = np.array(lst_allowed_nodes)[np_capabilities_ranking]
      np_capabilities_sorted = np.array(lst_capabilities)[np_capabilities_ranking]

      good_indexes = np.where(np_capabilities_sorted >= min_gpu_capability)[0]

      good_nodes_sorted = list(map(lambda elem: str(elem), np_nodes_sorted[good_indexes][:n]))
      good_capabilities_sorted = list(map(lambda elem: float(elem), np_capabilities_sorted[good_indexes][:n]))
      lst_tuples = list(zip(good_nodes_sorted, good_capabilities_sorted))
      nr_found_workers = len(lst_tuples)

      if verbose >= 1:
        log_nodes_details()

      if nr_found_workers == n:
        final_log = "Successfully found {} workers: {}".format(nr_found_workers, good_nodes_sorted)
        color = 'g'
        ret = good_nodes_sorted
      else:
        final_log = "Unsuccessful search - only {}/{} workers qualify: {}".format(nr_found_workers, n, good_nodes_sorted)
        color = 'y'
        ret = [] if not permit_less else good_nodes_sorted
      #endif

      if verbose >= 1:
        self.P(final_log, color=color)

      return ret
    
    
    def _trim_offline_nodes_history(self):
      """
      Keep only the newest heartbeat of nodes silent for over a day.

      Returns
      -------
      None

      Notes
      -----
      Runs before each save, so nodes that go offline while the process is
      running stop holding two hours of history in memory and in `db.pkl`.
      Loading applies the same rule in `_set_network_heartbeats`.
      """
      with self.log.managed_lock_resource(NETMON_MUTEX):
        for hb_deque in self.__network_heartbeats.values():
          if len(hb_deque) > 1 and self.__heartbeat_age_seconds(hb_deque[-1]) > HISTORY_OFFLINE_TRIM_SECONDS:
            last_hb = hb_deque[-1]
            hb_deque.clear()
            hb_deque.append(last_hb)
      return


    def _snapshot_network_heartbeats_for_save(self):
      """
      Build a detached heartbeat snapshot suitable for persistence.

      Copies, under ``NETMON_MUTEX``, each node's deque of heartbeat
      references into a new deque, so the save can pickle the snapshot
      outside the lock while heartbeats keep arriving. The heartbeat dicts
      themselves are shared with the live store, not copied: a stored
      heartbeat is never changed after it is appended (compaction swaps in a
      new dict), and the former per-entry ``dict(hb)`` was only a shallow copy
      anyway. That per-entry copy held ``NETMON_MUTEX`` for 0.17-0.25 s at the
      median and over 1 s at p90 on the production network, blocking
      heartbeat ingress and CStore online checks for that long.

      Returns
      -------
      dict
        Mapping of node address (without prefix) to detached heartbeat deques:
        new ``deque`` objects with ``maxlen=HB_HISTORY`` that hold references
        to the stored heartbeat dicts.

      Notes
      -----
      Later appends to, or compaction of, the live deques do not change the
      snapshot. The pickled ``db.pkl`` content is the same as with the former
      per-entry copy.

      Examples
      --------
      >>> snapshot = self._snapshot_network_heartbeats_for_save()
      >>> snapshot[addr_no_prefix] is self.__network_heartbeats[addr_no_prefix]
      False
      >>> snapshot[addr_no_prefix][-1] is self.__network_heartbeats[addr_no_prefix][-1]
      True
      """
      with self.log.managed_lock_resource(NETMON_MUTEX):
        return {
          # Stored heartbeat dicts are never changed after append (compaction swaps in a new
          # dict), so copying references keeps the hold short; dict(hb) was shallow anyway.
          addr_no_prefix: deque(hb_deque, maxlen=self.HB_HISTORY)
          for addr_no_prefix, hb_deque in self.__network_heartbeats.items()
        }

    def network_save_status(self):
      """
      Persist the detached network heartbeat snapshot and epoch status.

      Notes
      -----
      The save flow first snapshots network heartbeats under ``NETMON_MUTEX``
      and then persists both the heartbeat snapshot and the epoch-manager
      status outside that mutex. Existing completion logs report total elapsed
      time together with the time spent under ``NETMON_MUTEX`` and the nested
      epoch-save duration.

      Returns
      -------
      None
      """
      self.P("Saving network map status...")
      self.start_timer("network_save_status")
      netmon_lock_start = time()
      self._trim_offline_nodes_history()
      heartbeats_snapshot = self._snapshot_network_heartbeats_for_save()
      netmon_lock_elapsed = time() - netmon_lock_start
      epoch_save_start = time()
      self.log.save_pickle_to_data(
        data=heartbeats_snapshot,
        fn=NETMON_DB,
        subfolder_path='network_monitor'
      )
      self.epoch_manager.save_status()
      epoch_save_elapsed = time() - epoch_save_start
      elapsed = self.end_timer("network_save_status")
      self.P(
        "Network map status saved in {:.2f} seconds (netmon_mutex={:.4f}s, epoch_save={:.4f}s)".format(
          elapsed, netmon_lock_elapsed, epoch_save_elapsed
        )
      )
      return
    
    
    def network_load_status(self, external_db=None):
      """
      Load network map status from previous session.
      """
      result = False
      
      if external_db is None:
        _fn = os.path.join(NETMON_DB_SUBFOLDER, NETMON_DB)
        db_file = self.log.get_data_file(_fn)
      else:
        db_file = external_db if os.path.isfile(external_db) else None
      #endif external_db is not None

      if db_file is not None:
        self.P("Previous nodes states found. Loading network map status...")
        __network_heartbeats = self.log.load_pickle(db_file)
        __network_heartbeats = self.__maybe_convert_node_id_address(__network_heartbeats)
        if __network_heartbeats is not None:
          # update the current network info with the loaded info
          # this means that all heartbeats received until this point
          # will be appended after the loaded ones 
          current_heartbeats = self.__network_heartbeats # save current heartbeats maybe already received
          self._set_network_heartbeats(__network_heartbeats) # load the history
          nr_loaded = len(self.__network_heartbeats)
          nr_received = len(current_heartbeats)
          previous_keys = set(self.__network_heartbeats.keys())
          current_keys = set(current_heartbeats.keys())
          not_present_keys = previous_keys - current_keys
          
          # keys are without prefix, so we add it
          not_present_addrs = [self.__network_heartbeats[x][-1].get(ct.HB.EE_ADDR, None) for x in not_present_keys]
          not_present_addrs = [x for x in not_present_addrs if x is not None]
          not_present_eeids = [self.__network_node_last_heartbeat(x).get(ct.EE_ID) for x in not_present_addrs]
          not_present_nodes = [f"{node_id}: {node_addr}" for node_id, node_addr in zip(not_present_eeids, not_present_addrs)]
          self.P("Current network of {} nodes inited with {} previous nodes".format(
            nr_received, nr_loaded), boxed=True
          )
          self.P("Nodes not present in current network: {}".format(not_present_nodes), color='r')
          # lock the NETMON_MUTEX
          # now put back the newest heartbeats we received before loading the history
          for addr in current_heartbeats:
            for data in current_heartbeats[addr]:
              # TODO: replace register_heartbeat with something simpler
              observation = data.get(CAPACITY_OBSERVATION)  # Only reinsert the original receipt of a live frame.
              self.__register_heartbeat(addr, data, update_received_time=False, exact_memory_at=data.get(EXACT_MEMORY_AT),
                                        capacity_received_at=observation[1] if observation else None)
          # unlock the NETMON_MUTEX
          # end for
          result = True
        else:
          msg = "Error loading network map status"
          msg += "\n  File: {}".format(db_file)
          msg += "\n  Size: {}".format(os.path.getsize(db_file))
          self.P(msg, color='r')
        #endif __network_heartbeats loaded ok
      else:
        self.P("No previous network map status found.", color='r')
      #endif db_file is not None
      self.state_already_loaded = True # register even the try failed
      return result
    
      
    def network_node_last_seen(self, addr, as_sec=True, dt_now=None):
      """
      Returns the `datetime` in local time when a particular remote node has last been seen
      according to its heartbeats or, when heartbeat receive is intentionally disabled,
      a fresh authorized network-summary snapshot.

      Parameters
      ----------
      addr : str
        the node address.
        
      as_sec: bool (optional)
        will returns seconds delta instead of actual date
        
      dt_now: datetime (optional)
        replace now datetime with given one. default uses current datetime

      Returns
      -------
      dt_remote_to_local : datetime
        the local datetime when node was last seen.
      
        OR
      
      elapsed: float
        number of seconds last seen
      

      """
      summary = self.__network_node_summary_entry_for_status(addr=addr, dt_now=dt_now)
      if summary is not None:
        if dt_now is None:
          dt_now = dt.now()
        elapsed = self.__network_summary_elapsed_seconds(summary_entry=summary, dt_now=dt_now)
        if as_sec:
          return elapsed
        return dt_now - timedelta(seconds=elapsed)

      hb = self.__network_node_last_heartbeat(addr=addr, return_empty_dict=True)
      if len(hb) == 0:
        return 9999999999 if as_sec else None

      ts = hb.get(ct.HB.RECEIVED_TIME)
      tz = self.log.timezone

      if ts is None:
        # if heartbeat is too old, we can't know when it was received
        # so we use the timestamp of the heartbeat
        ts = hb[ct.PAYLOAD_DATA.EE_TIMESTAMP]
        tz = hb.get(ct.PAYLOAD_DATA.EE_TIMEZONE)

      dt_remote_to_local = self.log.utc_to_local(ts, tz, fmt=ct.HB.TIMESTAMP_FORMAT)
      if dt_now is None:
        dt_now = dt.now()

      elapsed = dt_now.timestamp() - dt_remote_to_local.timestamp()

      if as_sec:
        return elapsed
      else:
        return dt_remote_to_local
    
    def network_node_past_temperatures_history(
      self, addr, minutes=60, dt_now=None, 
      reverse_order=True, return_timestamps=False, return_copy=True
    ):
      """
      Returns the temperature history of a remote node in the last `minutes` minutes.

      Parameters
      ----------
      
      addr : str
          address of the node
      minutes : int, optional
          minutes to look back, by default 60
      dt_now : datetime, optional
          override the now-time, by default None
      reverse_order : bool, optional  
          return the list in reverse order, by default True
              
      """
      result = None

      lst_heartbeats = self.__network_node_past_heartbeats_by_interval(
        addr=addr, minutes=minutes, dt_now=dt_now, reverse_order=reverse_order,
      )
      temperatures = [x[ct.HB.TEMPERATURE_INFO] for x in lst_heartbeats if x is not None]
      max_temps = [x['max_temp'] for x in temperatures if x is not None]
      temps = [x['temperatures'] for x in temperatures if x is not None]
      max_temp_sensor = [x['max_temp_sensor'] for x in temperatures if x is not None]

      result = {
        'all_sensors' : deepcopy(temperatures) if return_copy else temperatures,
        'max_temp'   : max_temps,
        'max_temp_sensor' :  max_temp_sensor[-1] if len(max_temp_sensor) > 0 else None,
      }
      return result
    
    
    def network_node_default_cuda(self, addr, as_int=True):
      """
      Returns the default CUDA device ID of a remote node.
      If no GPU is available, returns None.
      
      Parameters
      ----------
      addr : str
          The address of the remote node.
      as_int : bool, optional
          If True, returns the device ID as an integer, by default False (returns as string).
      
      Returns
      -------
      int or str or None
          The default CUDA device ID or None if no GPU is available.
      """
      return self.__network_node_default_cuda(addr=addr, as_int=as_int)
    
    
    def network_node_default_gpu_data(self, addr):
      result = {}
      gpus = self.__network_node_last_gpus(addr=addr)
      if len(gpus) > 0:
        device_id = self.__network_node_default_cuda(addr=addr)
        if not isinstance(device_id, int):
          device_id = 0
        result = deepcopy(gpus[device_id])
      return result
    

    def network_node_default_gpu_name(self, addr):
      """
      Returns the name of the default GPU of a remote node.
      If no GPU is available, returns None.
      """
      default_gpu = self.network_node_default_gpu_data(addr=addr)     
      return default_gpu.get('NAME', None)
    
    
    def network_node_default_gpu_total_mem(self, addr):
      """
      Returns the memory of the default GPU of a remote node.
      If no GPU is available, returns None.
      """
      default_gpu = self.network_node_default_gpu_data(addr=addr)     
      return default_gpu.get('TOTAL_MEM', None)
    
    
    def network_node_default_gpu_avail_mem(self, addr):
      """
      Returns the available memory of the default GPU of a remote node.
      If no GPU is available, returns None.
      """
      default_gpu = self.network_node_default_gpu_data(addr=addr)     
      return default_gpu.get('FREE_MEM', None)
    
    
    def network_node_default_gpu_load(self, addr):
      """
      Returns the load of the default GPU of a remote node.
      If no GPU is available, returns None.
      """
      default_gpu = self.network_node_default_gpu_data(addr=addr)     
      return default_gpu.get('GPU_USED', None)
    
    
    def network_node_default_gpu_usage(self, addr):
      """
      Returns the usage of the default GPU of a remote node.
      If no GPU is available, returns None.
      """
      return self.network_node_default_gpu_load(addr=addr)
    
    def network_node_last_gpu_status(self, addr):
      """
      Returns the last GPU status of a remote node.
      If no GPU is available, returns None.
      """
      gpus = self.__network_node_last_gpus(addr=addr)
      return deepcopy(gpus)
    
    
    def network_node_gpu_summary(self, addr):
      """
      Returns a summary of the GPU status of a remote node.
      If no GPU is available, returns None.
      """
      hb = self.__network_node_last_heartbeat(addr=addr, return_empty_dict=True)
      gpu_info = hb.get(ct.HB.GPU_INFO, None)
      return deepcopy(gpu_info)

    
      
    def network_node_default_gpu_history(
      self, addr, minutes=60, dt_now=None, 
      reverse_order=True, return_timestamps=False, return_copy=True
    ):
      lst_statuses, timestamps = [], []
      # CPU-only nodes do not have DEFAULT_CUDA. Avoid the diagnostic save path
      # in __network_node_default_cuda() during normal history API reads.
      if len(self.__network_node_last_gpus(addr=addr)) == 0:
        return (lst_statuses, timestamps) if return_timestamps else lst_statuses

      device_id = self.__network_node_default_cuda(addr=addr)
      if device_id is not None:
        result = self.__network_node_past_gpus_by_interval(
          addr=addr, minutes=minutes, dt_now=dt_now, 
          reverse_order=reverse_order, return_timestamps=return_timestamps,
        )
        if return_timestamps:
          lst_all_statuses, timestamps = result
        else:
          lst_all_statuses = result
          
        try:
          # TODO: fix this bug !
          lst_statuses = [x[device_id] for x in lst_all_statuses]
        except:
          pass
      
      if return_timestamps:
        return deepcopy(lst_statuses) if return_copy else lst_statuses, timestamps
      return deepcopy(lst_statuses) if return_copy else lst_statuses
      
    
    def network_node_default_gpu_average_avail_mem(self, addr, minutes=60, dt_now=None):
      result = None
      lst_statuses = self.network_node_default_gpu_history(
        addr=addr, minutes=minutes, dt_now=dt_now, return_copy=False
      )
      mem = [x['FREE_MEM'] for x in lst_statuses]
      try:
        val = np.mean(mem)
        result = round(val, 1) if not np.isnan(val) else None
      except:
        pass
      return result
    
    
    def network_node_default_gpu_average_load(self, addr, minutes=60, dt_now=None):
      result = None
      lst_statuses = self.network_node_default_gpu_history(
        addr=addr, minutes=minutes, dt_now=dt_now, return_copy=False
      )
      try:
        gpuload = [x['GPU_USED'] for x in lst_statuses]
        val = np.mean(gpuload)
        result = round(val, 1) if not np.isnan(val) else None
      except:
        pass
      return result
    
    
    def network_node_remote_time(self, addr):
      summary_node = self.__network_node_summary_node_for_display(addr=addr)
      if summary_node is not None:
        return summary_node.get("last_remote_time")
      hb = self.__network_node_last_heartbeat(addr=addr, return_empty_dict=True)
      result = hb.get(ct.HB.CURRENT_TIME)
      if result is None:
        summary = self.__network_node_summary_entry(addr=addr)
        if summary is not None:
          result = summary["node"].get("last_remote_time")
      return result
    
    
    def network_node_deploy_type(self, addr):
      summary_node = self.__network_node_summary_node_for_display(addr=addr)
      if summary_node is not None:
        return summary_node.get("deployment")
      hb = self.__network_node_last_heartbeat(addr=addr, return_empty_dict=True)
      result = hb.get(ct.HB.GIT_BRANCH)
      if result is None:
        summary = self.__network_node_summary_entry(addr=addr)
        if summary is not None:
          result = summary["node"].get("deployment")
      return result
    

    def network_node_is_supervisor(self, addr):
      summary_value = self.__network_node_summary_value_for_display(
        addr=addr, key=ct.PAYLOAD_DATA.NETMON_IS_SUPERVISOR, missing_default=None,
      )
      if summary_value is not SUMMARY_NOT_SELECTED:
        return _safe_summary_supervisor_bool(summary_value, default=None)
      hb = self.__network_node_last_heartbeat(addr=addr, return_empty_dict=True)
      if len(hb) == 0:
        summary = self.__network_node_summary_entry(addr=addr)
        if summary is not None:
          return _safe_summary_supervisor_bool(summary["node"].get(ct.PAYLOAD_DATA.NETMON_IS_SUPERVISOR), default=None)
      res = hb.get(ct.HB.EE_IS_SUPER, False)
      if res is None:
        res = False
      if isinstance(res, str):
        res = res.lower() == 'true'
      return res


    def network_node_addr(self, eeid, include_prefix=False):
      addr = None
      candidates = []
      for addr in self.all_nodes:
        if self.network_node_eeid(addr) == eeid:
          candidates.append(addr)
      if len(candidates) == 0:
        addr = None
      elif len(candidates) == 1:
        addr = candidates[0]
      else:
        # if there are multiple candidates, we will return the one with the most recent heartbeat
        lst_last_seen = [(addr, self.network_node_last_seen(addr=addr, as_sec=True)) for addr in candidates]
        addr = min(lst_last_seen, key=lambda x: x[1])[0]
      
      if include_prefix and addr is not None:
        addr = self._add_address_prefix(addr)
        
      return addr


    def network_node_eeid(self, addr):
      summary_node = self.__network_node_summary_node_for_display(addr=addr)
      if summary_node is not None:
        return summary_node.get(ct.PAYLOAD_DATA.NETMON_EEID, MISSING_ID)
      hb = self.__network_node_last_heartbeat(addr=addr, return_empty_dict=True)
      if len(hb) == 0:
        summary = self.__network_node_summary_entry(addr=addr)
        if summary is not None:
          return summary["node"].get(ct.PAYLOAD_DATA.NETMON_EEID, MISSING_ID)
      return hb.get(ct.EE_ID, MISSING_ID)

    def network_node_has_did(self, addr: str):
      """ Returns True if the node has DID (Docker In Docker) enabled in the heartbeat."""
      summary_value = self.__network_node_summary_value_for_display(
        addr=addr, key="has_did",
      )
      if summary_value is SUMMARY_FIELD_MISSING:
        return False
      if summary_value is not SUMMARY_NOT_SELECTED:
        return _safe_bool(summary_value, default=False)
      hb = self.__network_node_last_heartbeat(addr=addr, return_empty_dict=True)
      return hb.get(ct.HB.DID, False)

    def network_node_comm_relay(self, addr: str):
      """Returns the communication relay of a remote node as indicated in the first heartbeat."""
      summary_node = self.__network_node_summary_node_for_display(addr=addr)
      if summary_node is not None:
        return summary_node.get(ct.PAYLOAD_DATA.NETMON_NODE_COMM_RELAY, '')
      hb = self.__network_node_last_heartbeat(addr=addr, return_empty_dict=True)
      if len(hb) == 0:
        summary = self.__network_node_summary_entry(addr=addr)
        if summary is not None:
          return summary["node"].get(ct.PAYLOAD_DATA.NETMON_NODE_COMM_RELAY, '')
      return hb.get(ct.HB.COMM_RELAY, '')

    def network_node_whitelist(self, addr):
      """Returns the whitelist of a remote node exactly as it was received in the heartbeat - naturally without any prefix."""
      summary_node = self.__network_node_summary_node_for_display(addr=addr)
      if summary_node is not None:
        return _safe_str_list(summary_node.get(ct.PAYLOAD_DATA.NETMON_WHITELIST, []))
      hb = self.__network_node_last_heartbeat(addr=addr, return_empty_dict=True)
      if len(hb) == 0:
        summary = self.__network_node_summary_entry(addr=addr)
        if summary is not None:
          return deepcopy(summary["node"].get(ct.PAYLOAD_DATA.NETMON_WHITELIST, ['<abnormal list>']))
      return deepcopy(hb.get(ct.HB.EE_WHITELIST, ['<abnormal list>']))
    
    def network_node_local_tz(self, addr, as_zone=True):
      summary_key = "node_tz" if as_zone else "node_utc"
      summary_node = self.__network_node_summary_node_for_display(addr=addr)
      if summary_node is not None:
        return summary_node.get(summary_key)
      result = None
      hb = self.__network_node_last_heartbeat(addr=addr, return_empty_dict=True)
      if isinstance(hb, dict):
        result = hb.get(ct.PAYLOAD_DATA.EE_TZ if as_zone else ct.PAYLOAD_DATA.EE_TIMEZONE)
      if result is None:
        summary = self.__network_node_summary_entry(addr=addr)
        if summary is not None:
          # NET_MON_01 summaries carry the user-facing status keys produced by
          # network_node_status(), not the original heartbeat constant names.
          result = summary["node"].get("node_tz" if as_zone else "node_utc")
      return result
      
    def network_node_today_heartbeats(self, addr, dt_now=None):
      """
      Returns the today (overridable via dt_now) heartbeats of a particular remote node.

      Parameters
      ----------
      addr : str
          address of the node
      dt_now : datetime, optional
          override the now-time, by default None
      """
      if dt_now is None:
        dt_now = dt.now()
      dt_now = dt_now.replace(hour=0, minute=0, second=0, microsecond=0)
      hbs = list(self.get_box_heartbeats(addr=addr, return_copy=False))
      for hb in hbs:
        ts = hb.get(ct.PAYLOAD_DATA.EE_TIMESTAMP)
        if ts is None:
          # Compact or locally generated records can lack a remote timestamp.
          # They are not useful for "today" filtering, but one malformed entry
          # must not make the public reader fail.
          continue
        dt_ts = self.log.utc_to_local(
          ts,
          remote_utc=hb.get(ct.PAYLOAD_DATA.EE_TIMEZONE),
          fmt=ct.HB.TIMESTAMP_FORMAT,
        )
        if dt_ts >= dt_now:
          yield deepcopy(hb)
      
            
    def network_node_is_secured(self, addr):
      summary_node = self.__network_node_summary_node_for_display(addr=addr)
      if summary_node is not None:
        return _safe_bool(summary_node.get(ct.PAYLOAD_DATA.NETMON_NODE_SECURED), default=False)
      hb = self.__network_node_last_heartbeat(addr=addr, return_empty_dict=True)
      if len(hb) == 0:
        summary = self.__network_node_summary_entry(addr=addr)
        if summary is not None:
          return _safe_bool(summary["node"].get(ct.PAYLOAD_DATA.NETMON_NODE_SECURED), default=False)
      return hb.get(ct.HB.SECURED, False)
    
    
    def network_node_pipelines(self, addr):
      """ 
      This function returns the pipelines of a remote node based on the cached information.
      Formerly, it was based on the heartbeat information as shown below, but now it is based on the cached information.
      
        hb = self.__network_node_last_heartbeat(addr=addr, return_empty_dict=True)
        return hb.get(ct.HB.CONFIG_STREAMS)
      
      """
      __addr_no_prefix = self.__remove_address_prefix(addr)
      with self.log.managed_lock_resource(NETMON_MUTEX):
        pipelines = self.__nodes_pipelines.get(__addr_no_prefix, {}).get(NetMonCt.PIPELINES, [])
      return deepcopy(pipelines)
    
    
    def network_node_pipeline_info(self, addr, pipeline):
      """
      This function returns the pipeline info of a remote node based on the cached information.
      Formerly, it was based on the heartbeat information as shown below, but now it is based on the cached information.
      
        hb = self.__network_node_last_heartbeat(addr=addr, return_empty_dict=True)
        return hb.get(ct.HB.CONFIG_STREAMS)
      
      """
      __addr_no_prefix = self.__remove_address_prefix(addr)
      pipelines = self.network_node_pipelines(addr=__addr_no_prefix)
      for pipeline_info in pipelines:
        if pipeline_info.get('NAME') == pipeline:
          return pipeline_info
      return {}
    
    
    def network_node_apps(self, addr):
      """
      This function returns the apps of a remote node based on the cached information.
      Formerly, it was based on the heartbeat information as shown below, but now it is based 
      on the cached information.
      """
      __addr_no_prefix = self.__remove_address_prefix(addr)
      with self.log.managed_lock_resource(NETMON_MUTEX):
        node_info = self.__nodes_pipelines.get(__addr_no_prefix, {})
        plugins_statuses = node_info.get(NetMonCt.PLUGINS_STATUSES, [])
        pipelines = node_info.get(NetMonCt.PIPELINES, [])
      # Copy cached pipeline data before shaping it into the public app view.
      # Otherwise callers could mutate INSTANCE_CONF / pipeline objects and
      # silently corrupt the monitor cache used by later status calls.
      plugins_statuses = deepcopy(plugins_statuses)
      pipelines = deepcopy(pipelines)
      apps = {}
      
      if isinstance(pipelines, list) and len(pipelines) > 0:
        for pipeline_info in pipelines:
          pipeline = pipeline_info.get(ct.NAME)
          pipeline_copy = deepcopy(pipeline_info)
          pipeline_copy.pop(ct.PLUGINS, None)  # remove plugins from pipeline info copy
          pipeline_copy.pop(ct.CONFIG_STREAM.DEEPLOY_SPECS, None)
          apps[pipeline] = {
            NetMonCt.INITIATOR : pipeline_info.get(ct.CONFIG_STREAM.K_INITIATOR_ADDR),
            NetMonCt.OWNER : pipeline_info.get(ct.CONFIG_STREAM.K_OWNER, None),
            NetMonCt.LAST_CONFIG : pipeline_info.get(ct.CONFIG_STREAM.LAST_UPDATE_TIME),
            NetMonCt.IS_DEEPLOYED : pipeline_info.get(ct.CONFIG_STREAM.IS_DEEPLOYED, False) == True,
            NetMonCt.DEEPLOY_SPECS : pipeline_info.get(ct.CONFIG_STREAM.DEEPLOY_SPECS, {}),
            NetMonCt.PIPELINE_DATA : pipeline_copy,
            NetMonCt.PLUGINS : {}
          }

          plugins = pipeline_info.get(ct.PLUGINS, [])
          for plugin_conf in plugins:
            signature = plugin_conf.get(ct.SIGNATURE)
            if signature is None:
              continue
            if signature not in apps[pipeline][NetMonCt.PLUGINS]:
              apps[pipeline][NetMonCt.PLUGINS][signature] = []
              instances = plugin_conf[ct.INSTANCES]
              for instance_conf in instances:
                instance_id = instance_conf.get(ct.INSTANCE_ID)
                instance_info = {
                  NetMonCt.PLUGIN_INSTANCE : instance_id,
                  NetMonCt.PLUGIN_START : instance_conf.get(ct.HB.ACTIVE_PLUGINS_INFO.INIT_TIMESTAMP),
                  NetMonCt.PLUGIN_LAST_ALIVE : instance_conf.get(ct.HB.ACTIVE_PLUGINS_INFO.EXEC_TIMESTAMP),
                  NetMonCt.PLUGIN_LAST_ERROR : instance_conf.get(ct.HB.ACTIVE_PLUGINS_INFO.LAST_ERROR_TIME),
                  NetMonCt.INSTANCE_CONF: instance_conf
                }
                for status_info in plugins_statuses:
                  # now we check for instance_id, pipeline, signature
                  if (
                    status_info.get(ct.HB.ACTIVE_PLUGINS_INFO.INSTANCE_ID) == instance_id and
                    status_info.get(ct.HB.ACTIVE_PLUGINS_INFO.STREAM_ID) == pipeline and
                    status_info.get(ct.HB.ACTIVE_PLUGINS_INFO.SIGNATURE) == signature
                  ):
                    instance_info[NetMonCt.PLUGIN_START] = status_info.get(ct.HB.ACTIVE_PLUGINS_INFO.INIT_TIMESTAMP)
                    instance_info[NetMonCt.PLUGIN_LAST_ALIVE] = status_info.get(ct.HB.ACTIVE_PLUGINS_INFO.EXEC_TIMESTAMP)
                    instance_info[NetMonCt.PLUGIN_LAST_ERROR] = status_info.get(ct.HB.ACTIVE_PLUGINS_INFO.LAST_ERROR_TIME)
                    break
                  #end found the plugin status
                #end search for status
                apps[pipeline][NetMonCt.PLUGINS][signature].append(instance_info)
              # end for each instance of the current signature
            # endif signature is new
          # end for each plugin
        # end for each pipeline
        
      # if isinstance(plugins_statuses, list) and len(plugins_statuses) > 0:
      #   for status in plugins_statuses:
      #     pipeline = status.get(ct.HB.ACTIVE_PLUGINS_INFO.STREAM_ID)
      #     signature = status.get(ct.HB.ACTIVE_PLUGINS_INFO.SIGNATURE)
      #     if pipeline not in apps:
      #       pipeline_info = self.network_node_pipeline_info(addr=__addr_no_prefix, pipeline=pipeline)

      #     if signature not in apps[pipeline][NetMonCt.PLUGINS]:
      #       apps[pipeline][NetMonCt.PLUGINS][signature] = []
      #     apps[pipeline][NetMonCt.PLUGINS][signature].append({
      #       NetMonCt.PLUGIN_INSTANCE      : status.get(ct.HB.ACTIVE_PLUGINS_INFO.INSTANCE_ID),
      #       NetMonCt.PLUGIN_START         : status.get(ct.HB.ACTIVE_PLUGINS_INFO.INIT_TIMESTAMP),
      #       NetMonCt.PLUGIN_LAST_ALIVE    : status.get(ct.HB.ACTIVE_PLUGINS_INFO.EXEC_TIMESTAMP),
      #       NetMonCt.PLUGIN_LAST_ERROR    : status.get(ct.HB.ACTIVE_PLUGINS_INFO.LAST_ERROR_TIME),
      #     })
      # else:
      #   pass # maybe some other logic to be added here
      return apps
    
    
    def network_known_apps(self, target_nodes=None):
      """
      This function returns the apps of all remote ONLINE nodes based on the cached information.
      """
      apps = {}
      fails = {}
      if target_nodes is None:
        with self.log.managed_lock_resource(NETMON_MUTEX):
          target_nodes = list(self.__nodes_pipelines.keys())
      for addr in target_nodes:
        # Pipeline definitions remain NET_CONFIG_MONITOR-sourced; summary
        # liveness is only a routing/display preflight for nodes whose
        # heartbeats are intentionally not consumed locally.
        if self.network_node_is_online_for_control(addr=addr):
          node_apps = self.network_node_apps(addr=addr)
          if len(node_apps) == 0:
            fails[addr] = self.network_node_pipelines(addr=addr)
          full_addr = self._add_address_prefix(addr)
          apps[full_addr] = node_apps
      if len(fails) > 0:
        self.P("Failed to get plugin infor for following nodes(pipelines):\n{}".format(
            json.dumps(fails, indent=2)
          ), color='r'
        )
      return apps

    def network_known_pipelines(self, target_nodes=None):
      """
      This function returns the pipelines of all remote ONLINE nodes based on the cached information.
      """
      apps = {}
      fails = {}
      if target_nodes is None:
        with self.log.managed_lock_resource(NETMON_MUTEX):
          target_nodes = list(self.__nodes_pipelines.keys())
      for addr in target_nodes:
        # See network_known_apps(): this only exposes cached NET_CONFIG data
        # when a node is fresh enough for control routing.
        if self.network_node_is_online_for_control(addr=addr):
          node_apps = self.network_node_pipelines(addr=addr)
          # Filter out admin_pipeline entries
          filtered_apps = []
          for pipeline in node_apps:
            pipeline_name = pipeline.get(ct.CONFIG_STREAM.K_NAME)
            if pipeline_name != "admin_pipeline":
              filtered_apps.append(pipeline)
          full_addr = self._add_address_prefix(addr)
          apps[full_addr] = filtered_apps
      if len(fails) > 0:
        self.P("Failed to get plugin infor for following nodes(pipelines):\n{}".format(
          json.dumps(fails, indent=2)
        ), color='r'
        )
      return apps
        
    
    def network_node_hb_interval(self, addr):
      hb = self.__network_node_last_heartbeat(addr=addr, return_empty_dict=True)
      return hb.get(ct.HB.EE_HB_TIME)
  
    
    def network_node_status(self, addr, min_uptime=60, dt_now=None):
      summary = self.__network_node_summary_entry_for_status(addr=addr, dt_now=dt_now)
      if summary is not None:
        summary_status = self.__network_node_summary_status(
          addr=addr, dt_now=dt_now, summary_entry=summary,
        )
        if summary_status is not None:
          return summary_status

      try:
        eeid = self.network_node_eeid(addr)
        avail_disk = self.__network_node_last_available_disk(addr=addr, norm=False)
        avail_disk_prc = round(self.__network_node_last_available_disk(addr=addr, norm=True),3)

        avail_mem = self.__network_node_last_available_memory(addr=addr, norm=False)
        avail_mem_prc = round(self.__network_node_last_available_memory(addr=addr, norm=True), 3)

        is_alert_disk = avail_disk_prc < 0.15
        is_alert_ram = avail_mem_prc < 0.15

        #comms
        dct_comms = self.network_node_last_comm_info(addr=addr)
        #end comms

        dct_gpu_capability = self.network_node_default_gpu_capability(addr=addr)
        gpu_name = dct_gpu_capability['NAME']
        
        score=dct_gpu_capability['WEIGHTED_CAPABILITY']
        
        uptime_sec = round(self.__network_node_uptime(addr=addr, as_minutes=False),2)      
        uptime_min = uptime_sec / 60
        ok_uptime = uptime_sec >= (min_uptime * 60)
        
        working_status = self.network_node_simple_status(addr=addr, dt_now=dt_now)
        is_online = working_status == ct.DEVICE_STATUS_ONLINE
        
        recent = self.network_node_is_recent(addr=addr, dt_now=dt_now)
        # These compact scalar fields let non-oracle nodes perform command and
        # deploy preflight from oracle summaries without receiving every peer
        # heartbeat. They are not trust, epoch, or pipeline/config evidence.
        total_cpu_cores = self.network_node_total_cpu_cores(addr)
        avail_cpu_cores = self.network_node_avail_cpu_cores(addr)
        avg_avail_cpu_cores = self.network_node_get_cpu_avail_cores(addr, minutes=60, dt_now=dt_now)
        cpu_used = self.__network_node_last_cpu_used(addr=addr)
        total_mem = self.network_node_total_mem(addr)
        total_disk = self.network_node_total_disk(addr)
        has_did = self.network_node_has_did(addr)

        trusted = recent and is_online and ok_uptime
        trust_val = exponential_score(left=0, right=min_uptime * 4, val=uptime_min, normed=True, right_is_better=True)
        trust = 0 if not is_online else round(trust_val,3)
        trust = trusted * trust
        
        score = round(score * trust_val,2)
        if trusted and score == 0:
          score = 10
          
        cpu_past1h = round(np.mean(self.__network_node_past_cpu_used_by_interval(addr=addr, minutes=60, dt_now=dt_now)),2)
        cpu_past1h = cpu_past1h if not np.isnan(cpu_past1h) else None
        main_loop_time = self.network_node_main_loop(addr) 
        main_loop_freq = 0 if main_loop_time == 0 else 1 / (main_loop_time + 1e-14)
        
        trust_info = 'NORMAL_EVAL'

        # Cpu temperature history analysis
        temp_hist = self.network_node_past_temperatures_history(
          addr=addr, minutes=60, dt_now=dt_now,
          reverse_order=True, return_copy=False,
        )

        max_temperature = temp_hist['max_temp'] # get pre-processed max temperatures

        cpu_temp = max_temperature[-1] if len(max_temperature) > 0 else -1
        cpu_temp_past1h = np.mean(max_temperature) if len(max_temperature) > 0 else -1
        
        # Gpu temperature history analysis
        gpu_hist = self.network_node_default_gpu_history(
          addr=addr, minutes=60, dt_now=dt_now, reverse_order=True, return_copy=False)

        gpu_temp_hist = [x['GPU_TEMP'] for x in gpu_hist]
        gpu_temp = gpu_temp_hist[-1] if len(gpu_temp_hist) > 0 else None
        gpu_temp_past1h = np.mean(gpu_temp_hist) if len(gpu_temp_hist) > 0 else None
        
        gpu_fan_hist = [x.get('GPU_FAN_SPEED', None) for x in gpu_hist]
        if None in gpu_fan_hist:
          gpu_fan = None
          gpu_fan_past1h = None
        elif len(gpu_fan_hist) == 0:
          gpu_fan = None
          gpu_fan_past1h = None
        elif any(isinstance(x, str) for x in gpu_fan_hist):
          # Handle the case when the fan speed is a string
          # Meaning errors most of the time ()
          gpu_fan = None
          gpu_fan_past1h = None
        else:
          gpu_fan = gpu_fan_hist[-1]
          gpu_fan_past1h = np.mean(gpu_fan_hist)

        is_secured = self.network_node_is_secured(addr)
        trusted = is_secured and trusted

        dct_result = dict(
          address=self._add_address_prefix(addr),
          eth_address=self.node_address_to_eth_address(addr),
          trusted=trusted,
          trust=trust,
          secured=is_secured,
          whitelist=self.network_node_whitelist(addr),
          trust_info=trust_info,
          is_supervisor=self.network_node_is_supervisor(addr),
          working=working_status,
          recent=recent,
          deployment=self.network_node_deploy_type(addr) or "Unknown",
          version=self.network_node_version(addr),
          py_ver=self.network_node_py_ver(addr),
          last_remote_time=self.network_node_remote_time(addr),
          node_tz=self.network_node_local_tz(addr),
          node_utc=self.network_node_local_tz(addr, as_zone=False),
          
          r1fs_id=self.network_node_r1fs_id(addr),
          r1fs_online=self.network_node_r1fs_online(addr),
          r1fs_relay=self.network_node_r1fs_relay(addr),
          comm_relay=self.network_node_comm_relay(addr),

          main_loop_avg_time=main_loop_time,
          main_loop_freq=round(main_loop_freq, 2),
          
          pipelines_count=len(self.network_node_pipelines(addr)) - 1,
          
          # main_loop_cap
          uptime=self.log.elapsed_to_str(uptime_sec),
          last_seen_sec=round(self.network_node_last_seen(addr, as_sec=True, dt_now=dt_now),2),
          
          avail_disk=avail_disk,
          avail_disk_prc=avail_disk_prc,
          total_disk=total_disk,
          is_alert_disk=is_alert_disk,

          total_mem=total_mem,
          avail_mem=avail_mem,  
          avail_mem_prc=avail_mem_prc,  
          is_alert_ram=is_alert_ram,    
          
          total_cpu_cores=total_cpu_cores,
          avail_cpu_cores=avail_cpu_cores,
          avg_avail_cpu_cores=avg_avail_cpu_cores,
          cpu_used=cpu_used,
          cpu_past1h=cpu_past1h,        
          cpu_temp=cpu_temp,
          cpu_temp_past1h=cpu_temp_past1h,

          gpu_load_past1h=self.network_node_default_gpu_average_load(addr=addr, minutes=60, dt_now=dt_now),
          gpu_mem_past1h=self.network_node_default_gpu_average_avail_mem(addr=addr, minutes=60, dt_now=dt_now),

          gpu_temp=gpu_temp,
          gpu_temp_past1h=gpu_temp_past1h,

          gpu_fan=gpu_fan,
          gpu_fan_past1h=gpu_fan_past1h,

          gpu_name=gpu_name,
          SCORE=score,        
          
          eeid=eeid,
          has_did=has_did,
          #comms:
          comms=dct_comms,
          #end comms
          tags=self.get_network_node_tags(addr),
        )
      except Exception as exc:
        self._report_node_status_error(addr, exc)  # Direct callers still receive the original reader exception.
        raise
      return dct_result    
    
    
    def __empty_network_node_history(self):
      return OrderedDict(dict(
        total_disk=None,
        current_disk=None,
        total_mem=None,
        mem_avail_hist=[],
        cpu_hist=[],
        gpu_mem_total=None,
        gpu_load_hist=[],
        gpu_mem_avail_hist=[],
        gpu_temp_hist=[],
        gpu_temp_max_allowed=None,
        temperatures=[],
        max_temperature=[],
        max_temp_sensor=None,
        timestamps=[],
      ))


    def network_node_history(self, addr, minutes=8*60, dt_now=None, reverse_order=True, hb_step=4):
      # Keep production history reads non-fatal. CPU-only nodes legitimately
      # have CPU/memory timestamps without a matching GPU timestamp series.
      HIST_DEBUG = False
      lst_heartbeats = self.__network_node_past_heartbeats_by_interval(
        addr=addr, minutes=minutes, dt_now=dt_now,
        reverse_order=True,
      )
      if len(lst_heartbeats) == 0:
        return self.__empty_network_node_history()
      last_hb = lst_heartbeats[0]
        
      timestamps = self.__get_timestamps(lst_heartbeats)
      hb = self.__network_node_last_heartbeat(addr)
      
      cpu_hist = self.__network_node_past_cpu_used_by_interval(
        addr=addr, minutes=minutes,  dt_now=dt_now, return_timestamps=HIST_DEBUG,
        reverse_order=True,
      )
            
      mem_avail_hist = self.__network_node_past_available_memory_by_interval(
        addr=addr, minutes=minutes, 
        reverse_order=True, norm=False,
        # dt_now=dt_now, # must implement
      )

      gpu_hist = self.network_node_default_gpu_history(
        addr=addr, minutes=minutes, dt_now=dt_now, return_timestamps=HIST_DEBUG,        
        reverse_order=True, 
      )
      
      current_disk = self.__network_node_last_available_disk(
        addr=addr, norm=False
      )

      # Temperature history analysis
      temp_hist = self.network_node_past_temperatures_history(
        addr=addr, minutes=minutes, dt_now=dt_now,
        reverse_order=True,
      )
      temperatures = temp_hist['all_sensors'] # this is unused for the moment and show ALL sensors
      max_temperature = temp_hist['max_temp'] # get pre-processed max temperatures
      max_temp_sensor = temp_hist['max_temp_sensor'] # get last max-temp sensor
      
      if HIST_DEBUG: # debug / sanity-checks
        cpu_hist, cpu_timestamps = cpu_hist
        gpu_hist, gpu_timestamps = gpu_hist
        assert hb == last_hb
        assert timestamps == cpu_timestamps      
        assert timestamps == gpu_timestamps
      # endif debug

      gpu_load_hist = [x['GPU_USED'] for x in gpu_hist]
      gpu_mem_avail_hist = [x['FREE_MEM'] for x in gpu_hist]
      
      gpu_temp_hist = [x['GPU_TEMP'] for x in gpu_hist]
      gpu_temp_max_allowed = gpu_hist[-1]['GPU_TEMP_MAX'] if len(gpu_hist) > 0 else None
      
      total_disk=hb[ct.HB.TOTAL_DISK]
      total_mem=hb[ct.HB.MACHINE_MEMORY]
      gpu_mem_total = gpu_hist[0]['TOTAL_MEM'] if len(gpu_hist) > 0 else None
      
      # we assume data is from oldest to last newest (reversed order)
      timestamps = timestamps[::hb_step]
      cpu_hist = cpu_hist[::hb_step]
      mem_avail_hist = mem_avail_hist[::hb_step]
      gpu_load_hist = gpu_load_hist[::hb_step]
      gpu_mem_avail_hist = gpu_mem_avail_hist[::hb_step]
      temperatures = temperatures[::hb_step]
      max_temperature = max_temperature[::hb_step]
      gpu_temp_hist = gpu_temp_hist[::hb_step]
      
      
      if not reverse_order:
        timestamps = list(reversed(timestamps))
        cpu_hist = list(reversed(cpu_hist))
        mem_avail_hist = list(reversed(mem_avail_hist))
        gpu_load_hist = list(reversed(gpu_load_hist))
        gpu_mem_avail_hist = list(reversed(gpu_mem_avail_hist))
        temperatures = list(reversed(temperatures))
        max_temperature = list(reversed(max_temperature))
        gpu_temp_hist = list(reversed(gpu_temp_hist))
      
      dct_result = OrderedDict(dict(
        total_disk=total_disk,
        current_disk=current_disk,
        total_mem=total_mem,
        mem_avail_hist=mem_avail_hist,
        cpu_hist=cpu_hist,
        gpu_mem_total=gpu_mem_total,
        gpu_load_hist=gpu_load_hist,
        gpu_mem_avail_hist=gpu_mem_avail_hist,
        gpu_temp_hist=gpu_temp_hist,
        gpu_temp_max_allowed=gpu_temp_max_allowed,
        temperatures=temperatures, # should we add this ?
        max_temperature=max_temperature,
        max_temp_sensor=max_temp_sensor,
        timestamps=timestamps,
      ))
      
      return dct_result

    def __get_tag_from_heartbeat(self, hb, tag_suffix, only_value=False):
      """
      Private method to get a specific tag value from heartbeat data.
      
      Args:
        hb: The heartbeat data dictionary
        tag_suffix: The suffix to look for in the heartbeat data (e.g., 'DC', 'REG', 'CT')
        only_value: If True, return only the value part; if False, return the full tag
        
      Returns:
        The tag value if found, None otherwise
      """
      if isinstance(hb, dict):
        # Construct the full key and get directly from heartbeat
        full_key = f"{ct.HB.PREFIX_EE_NODETAG}{tag_suffix}"
        v = hb.get(full_key)
        
        if v is not None:
          if not v:
            return None
          if isinstance(v, str):
            v = v.strip()
            if v == '' or v.lower() in ['none', 'null']:
              return None
          
          if isinstance(v, bool):
            return v if only_value else (tag_suffix if v else None)
          else:
            return v if only_value else f"{tag_suffix}:{v}"
      return None

    def get_network_node_tags(self, node_address):
      """
      Gets all tags for a network node.

      When the node's status comes from an oracle summary, the summary's
      ``tags`` list is returned (only its string entries). Otherwise the tags
      are read from the newest stored heartbeat: every ``EE_NT_*`` key gives
      ``"SUFFIX:value"`` (or just ``"SUFFIX"`` for a True flag), False, empty
      and ``none``/``null`` values are skipped, and the
      ``network_node_get_tag_*`` helpers add any tag they find. Duplicates
      are removed.

      This runs for every known node on every status pass and only reads tag
      keys, so the newest heartbeat is read in place instead of deep-copied:
      the tags it returns are new strings, the ``network_node_get_tag_*``
      helpers already read the uncopied heartbeat, and stored heartbeats are
      never changed after append. The deep copy cost about 0.5 ms per node per
      pass.

      Parameters
      ----------
      node_address : str
        The address of the node, with or without the address prefix.

      Returns
      -------
      list of str
        A list of tags associated with the node, in no particular order.
        An empty list when the selected summary has no usable ``tags``, or
        when the heartbeat carries no tags.

      Raises
      ------
      ValueError
        When the node's status does not come from an oracle summary and no
        heartbeat is stored for it.

      Notes
      -----
      Errors raised by a ``network_node_get_tag_*`` helper are logged and
      that tag is skipped. The stored heartbeat is not modified.

      Examples
      --------
      >>> sorted(self.get_network_node_tags(node_address))
      ['CT:FR', 'DC:HOSTINGER', 'IS_KYB', 'REG:EU']
      """

      summary_tags = self.__network_node_summary_value_for_display(
        addr=node_address, key="tags",
      )
      if summary_tags is SUMMARY_FIELD_MISSING:
        return []
      if isinstance(summary_tags, list):
        return [tag for tag in summary_tags if isinstance(tag, str)]
      if summary_tags is not SUMMARY_NOT_SELECTED:
        return []

      result = []
      # Read the stored heartbeat in place, without the deep copy (about 0.5 ms per node per pass):
      # it is only read here, only new strings leave this method, and stored heartbeats never change.
      hb = self.__network_node_last_heartbeat(node_address)
      # get tags from HB.
      if isinstance(hb, dict):
        with self.log.managed_lock_resource(NETMON_MUTEX):
          tags = {key: value for key, value in hb.items() if key.startswith(ct.HB.PREFIX_EE_NODETAG)}
        for tag_key in tags.keys():
          tag_key_clean = tag_key.replace(ct.HB.PREFIX_EE_NODETAG, '')
          tag = self.__get_tag_from_heartbeat(tags, tag_key_clean, only_value=False)
          if tag:
            result.append(tag)

      # get remaining tags that are not in HB (from DB or other source).
      other_tags = []

      for method_name in dir(self):
        if method_name.startswith(f"network_node_get_tag_"):
          tag_name = method_name.replace("network_node_get_tag_", "").upper()
          _method = getattr(self, method_name)
          if callable(_method):
            try:
              tag = _method(addr=node_address, only_value=False)
              if tag:
                other_tags.append(tag)
            except Exception as e:
              self.P(f"Error getting tag by calling _method {method_name}: {e}", color='r')
      result = result + other_tags
      result = list(set(result))

      return result

    def network_node_get_tag_is_kyb(self, addr, only_value=True):
      hb = self.__network_node_last_heartbeat(addr)
      return self.__get_tag_from_heartbeat(hb, ct.HB.TAG_IS_KYB, only_value=only_value)

    def network_node_get_tag_dc(self, addr, only_value=True):
      hb = self.__network_node_last_heartbeat(addr)
      return self.__get_tag_from_heartbeat(hb, ct.HB.TAG_DC, only_value=only_value)

    def network_node_get_tag_reg(self, addr, only_value=True):
      hb = self.__network_node_last_heartbeat(addr)
      return self.__get_tag_from_heartbeat(hb, ct.HB.TAG_REG, only_value=only_value)

    def network_node_get_tag_ct(self, addr, only_value=True):
      hb = self.__network_node_last_heartbeat(addr)
      return self.__get_tag_from_heartbeat(hb, ct.HB.TAG_CT, only_value=only_value)

    # End node tags.
  #endif


if __name__ == '__main__':
  from naeural_core import Logger
  l = Logger(lib_name='tstn', base_folder='.', app_folder='_local_cache')
  network_heartbeats = l.load_pickle_from_output('test_network_heartbeats.pkl')
  
  str_dt = '2023-05-25 18:13:00'
  dt_now = None # l.str_to_date(str_dt)
  addrs = list(network_heartbeats.keys())
  # TODO: change address here to the address of gts-test2
  addr = addrs[0]
  
  nmon = NetworkMonitor(log=l)
  nmon._set_network_heartbeats(network_heartbeats)
  res = {}
  for addr in addrs:
    if addr == addrs[0]:
      print()
    res[addr] = nmon.network_node_status(addr=addr, min_uptime=120, dt_now=dt_now)
  l.P("Results:\n{}".format(
    json.dumps(res, indent=4), 
  ))
  l.P(nmon.network_node_history(addr))
  
