"""
TODO:
 This data MUST be delivered via dAuth to all nodes in the network.

# Mainnet & Testnet

EE_GENESIS_EPOCH_DATE="2025-02-03 17:00:00"
EE_EPOCH_INTERVALS=24
EE_EPOCH_INTERVAL_SECONDS=3600

# Devnet
EE_GENESIS_EPOCH_DATE="2025-01-24 00:00:00"
EE_EPOCH_INTERVALS=1
EE_EPOCH_INTERVAL_SECONDS=3600


  
"""
import uuid
import json
import os
from inspect import Parameter, signature

import numpy as np

from datetime import datetime, timedelta, timezone
from collections import defaultdict, deque
from copy import deepcopy
from threading import Lock
from time import monotonic, time, sleep


from naeural_core import constants as ct
from naeural_core.utils import Singleton

from naeural_core.main.ver import __VER__ as CORE_VERSION
from ratio1 import version as SDK_VERSION

try:
  from ver import __VER__ as NODE_VERSION
except Exception as e:
  NODE_VERSION = 'CORE'

EPOCH_MANAGER_VERSION = '0.3.1'

EPOCH_MAX_VALUE = ct.EPOCH_MAX_VALUE


DEFAULT_NODE_ALERT_INTERVAL = ct.DEFAULT_EPOCH_INTERVAL_SECONDS


SUPERVISOR_MIN_AVAIL_UINT8 = int(ct.SUPERVISOR_MIN_AVAIL_PRC * EPOCH_MAX_VALUE)

FN_NAME = 'epochs_status.pkl'
FN_SUBFOLDER = 'network_monitor'
FN_FULL = FN_SUBFOLDER + '/' + FN_NAME

EPOCHMON_MUTEX = 'epochmon_mutex'
NETWORK_STATS_MUTEX = 'network_stats_mutex'


INITIAL_SYNC_EPOCH = 0  # TODO: add initial sync epoch

STATS_CACHE_REFRESH_SECONDS = 60 * 2  # 2s minutes
CACHE_DATA_REFRESH_SECONDS = 60 * 10  # 10 minutes

try:
  EPOCH_MANAGER_DEBUG = int(os.environ.get(ct.EE_EPOCH_MANAGER_DEBUG, 1))
except Exception as e:
  EPOCH_MANAGER_DEBUG = 1

SYNC_SIGNATURES = 'SIGNATURES'
SYNC_AGREEMENT_CID = 'AGREEMENT_CID'
SYNC_SIGNATURES_CID = 'SIGNATURES_CID'
SYNC_LAST_EPOCH = 'LAST_SYNC_EPOCH'
SYNC_NODES = 'NODES'

SYNC_SAVES_TS = 'SAVES_UTC'
SYNC_SAVES_EP = 'SAVE_EPOCHS'
SYNC_RESTARTS = 'EM_RESTARTS_UTC'
SYNC_RELOADS = 'EM_RELOADS_UTC'
FAULTY_EPOCHS = 'FAULTY_EPOCHS'

_FULL_DATA_TEMPLATE_EXTRA = {
  SYNC_LAST_EPOCH : INITIAL_SYNC_EPOCH,
  SYNC_SAVES_TS : [],
  SYNC_SAVES_EP : [],
  SYNC_RESTARTS : [],
  SYNC_RELOADS : [],
  # TODO: should this be in FULL_DATA_MANDATORY_FIELDS?
  SYNC_SIGNATURES : defaultdict(dict),
  SYNC_AGREEMENT_CID : {},
  SYNC_SIGNATURES_CID : {},
  # In this list will be stored the epochs where consensus was not reached.
  # For those epochs all nodes with a license associated previously
  # will be considered as fully available.
  FAULTY_EPOCHS : [],
  
  ct.EE_GENESIS_EPOCH_DATE_KEY : None,
  ct.BASE_CT.EE_EPOCH_INTERVALS_KEY : None,
  ct.BASE_CT.EE_EPOCH_INTERVAL_SECONDS_KEY : None,
}

_FULL_DATA_MANDATORY_FIELDS = [
  SYNC_NODES,
  ct.EE_GENESIS_EPOCH_DATE_KEY ,
  ct.BASE_CT.EE_EPOCH_INTERVALS_KEY,
  ct.BASE_CT.EE_EPOCH_INTERVAL_SECONDS_KEY ,
]

_FULL_DATA_INFO_KEYS = [
  SYNC_SAVES_TS,
  SYNC_SAVES_EP,
  SYNC_RESTARTS,
  SYNC_RELOADS,
  # TODO: maybe exclude this from info?
  FAULTY_EPOCHS,
]

SYNC_HISTORY_SIZE = 10
CURR_GAP_ERRORS_MAXLEN = 100

class EPCT:
  NAME = 'name'
  ID = 'id'
  EPOCHS = 'epochs'
  LOCAL_EPOCHS = 'local_epochs'
  ALERTS = 'alerts'
  LAST_ALERT_TS = 'last_alert_ts'
  CURRENT_EPOCH = 'current_epoch'
  HB_TIMESTAMPS = 'hb_dates'
  HB_COUNT = 'hb_count'
  FIRST_SEEN = 'first_seen'
  LAST_SEEN = 'last_seen'
  LAST_EPOCH = 'last_epoch'
  
  LAST_EPOCH_RESTARTS = 'last_epoch_restarts'

  SIGNATURES = 'signatures'
  
  CURR_AVAIL_SECONDS = 'current_avail_seconds'
  CURR_SEGMENT_START = 'current_segment_start'
  CURR_LAST_HB = 'current_last_hb'
  CURR_BAD_GAPS = 'current_bad_gaps'
  CURR_GAP_ERRORS = 'current_gap_errors'
  CURR_NEEDS_RECALC = 'current_needs_recalc'
  

_NODE_TEMPLATE = {
  EPCT.NAME           : None,
  EPCT.EPOCHS         : defaultdict(int),
  EPCT.LOCAL_EPOCHS   : defaultdict(int),
  EPCT.ALERTS         : 0,
  EPCT.LAST_ALERT_TS  : 0,
  EPCT.FIRST_SEEN     : None,    
  EPCT.LAST_SEEN      : None,
  
  EPCT.LAST_EPOCH_RESTARTS : [], # this will not function without a save-reload mechanism
  EPCT.CURR_AVAIL_SECONDS : 0,
  EPCT.CURR_SEGMENT_START : None,
  EPCT.CURR_LAST_HB : None,
  EPCT.CURR_BAD_GAPS : 0,
  EPCT.CURR_GAP_ERRORS : deque(maxlen=CURR_GAP_ERRORS_MAXLEN),
  EPCT.CURR_NEEDS_RECALC : False,
  
  EPCT.CURRENT_EPOCH  : {
    EPCT.ID               : None,
    EPCT.HB_TIMESTAMPS   : set(),
  },
  
  EPCT.LAST_EPOCH : {
    EPCT.ID : None,
    EPCT.HB_TIMESTAMPS : set(),
  }
}

def str2date(date_str):
  return datetime.strptime(date_str, "%Y-%m-%d %H:%M:%S")

def _get_node_template(name):
  data = deepcopy(_NODE_TEMPLATE)
  data[EPCT.NAME] = name
  return data


class EpochsManager(Singleton):
  
  def build(self, owner, debug_date=None, debug=None):
    """

    """
    if debug is None:
      debug = EPOCH_MANAGER_DEBUG

    self.__last_state_log = 0

    self._epoch_era_setup()
    
    self.owner = owner
    self.__current_epoch = None
    self.cached_data = {}
    self._last_cached_data_refresh = None
    self._cached_data_dirty_nodes = set()
    self._dirty_signature_epochs = set()
    self.__save_generation = 0  # Incremented with snapshot creation under EPOCHMON_MUTEX.
    self.__last_persisted_generation = 0  # Only the serialized disk writer changes this.
    self.__persist_lock = Lock()  # Disk writes must finish in generation order or be superseded.
    self._save_cache_signatures = {}
    self._save_cache_agreement_cid = {}
    self._save_cache_signatures_cid = {}
    self.__data = {}
    self.__full_data = {}
    self.__eth_to_node = {}
    # Internal addresses already in `__eth_to_node`, so a lookup miss converts only new nodes.
    self.__eth_mapped_nodes = set()
    
    # Readers capture one generation, including its successful publication time.
    self.__stats_snapshot = (None, None)
    self.__next_row_warning = 0  # A single failed metadata reader can recur on each refresh.
    self.__last_stats_attempt = None  # Throttle failed builds without refreshing the age of good data.
    self.__stats_started = time()  # Track a stalled first build as well as old snapshots.
    self.__last_stats_warning = 0
    
    try:
      debug = int(debug)
    except Exception as e:
      self.P("Error setting debug: {}".format(e), color='r')
      debug = 1
    self.__debug = debug
    self._set_dbg_date(debug_date)

    loaded = self._load_status()
    self.__initialize_signature_save_cache()
    self.__ensure_current_node_registered()
    self.maybe_close_epoch()

    self.P(
      "EpochsMgr v{}, dbg:{}, epoch #{}, GENESIS=[{}] Int/Ep: {}, Sec/Int: {} ".format(
        EPOCH_MANAGER_VERSION, self.__debug, 
        self.get_current_epoch(), self.__genesis_date_str,
        self.__epoch_intervals, self.__epoch_interval_seconds,
      ),
      color='m',
      boxed=True
    )
    return

  def __diagnostic_snapshot(self, source):
    """Detach an epoch diagnostic view while holding the node table stable.

    Datetime values are immutable. A shallow copy of each timestamp set preserves
    exact values and avoids re-serializing every datetime while holding the mutex.

    Parameters
    ----------
    source : dict
      The live node table or its containing full-state dictionary.

    Returns
    -------
    dict
      A detached snapshot, including any historical extension fields.

    Examples
    --------
    The public data and full_data properties share this snapshot operation.
    """
    with self.log.managed_lock_resource(EPOCHMON_MUTEX):
      memo = {}
      for node in self.__data.values():
        for key in (EPCT.CURRENT_EPOCH, EPCT.LAST_EPOCH):
          timestamps = node.get(key, {}).get(EPCT.HB_TIMESTAMPS)
          if isinstance(timestamps, set):
            memo[id(timestamps)] = timestamps.copy()  # Only immutable datetimes are shared.
      return deepcopy(source, memo)  # Other mutable fields retain normal recursive-copy semantics.

  @property
  def data(self):
    return self.__diagnostic_snapshot(self.__data)

  @property
  def full_data(self):
    return self.__diagnostic_snapshot(self.__full_data)


  @property
  def genesis_date(self):
    return self.__genesis_date
  
  @property
  def epoch_length(self):
    return self.__epoch_intervals * self.__epoch_interval_seconds


  def _epoch_era_setup(self):    
    try:
      self.__epoch_intervals = int(os.environ.get(
        ct.BASE_CT.EE_EPOCH_INTERVALS_KEY, ct.DEFAULT_EPOCH_INTERVALS
      ))
      if ct.BASE_CT.EE_EPOCH_INTERVALS_KEY in os.environ:
        self.P("Epoch intervals set from ENV: {}".format(self.__epoch_intervals), color='m')
      else:
        self.P("Epoch intervals set from default: {}".format(self.__epoch_intervals), color='m')   
    except Exception as e:
      self.P("Error setting epoch intervals: {}. Defaulting.".format(e), color='r')
      self.__epoch_intervals = ct.DEFAULT_EPOCH_INTERVALS
      
    try:
      self.__epoch_interval_seconds = int(os.environ.get(
        ct.BASE_CT.EE_EPOCH_INTERVAL_SECONDS_KEY, ct.DEFAULT_EPOCH_INTERVAL_SECONDS
      ))
      if ct.BASE_CT.EE_EPOCH_INTERVAL_SECONDS_KEY in os.environ:
        self.P("Epoch interval seconds set from ENV: {}".format(self.__epoch_interval_seconds), color='m')
      else:
        self.P("Epoch interval seconds set from default: {}".format(self.__epoch_interval_seconds), color='m')
    except Exception as e:
      self.P("Error setting epoch interval seconds: {}. Defaulting.".format(e), color='r')
      self.__epoch_interval_seconds = ct.DEFAULT_EPOCH_INTERVAL_SECONDS
    
    # for Genesis epoch date is fair to use .replace(utc) in order to have a timezone aware date
    # and not consider the local timezone
    try:
      genesis_epoch_date_env = str(os.environ.get(ct.EE_GENESIS_EPOCH_DATE_KEY, ct.DEFAULT_GENESYS_EPOCH_DATE))
      if len(genesis_epoch_date_env) != len(ct.DEFAULT_GENESYS_EPOCH_DATE):
        genesis_epoch_date_env = ct.DEFAULT_GENESYS_EPOCH_DATE
      if ct.EE_GENESIS_EPOCH_DATE_KEY in os.environ:
        self.P("Genesis epoch date read from ENV: {}".format(genesis_epoch_date_env), color='m')
      else:
        self.P("Genesis epoch date set from default: {}".format(genesis_epoch_date_env), color='m')
    except Exception as e:
      self.P("Error setting genesis epoch date: {}. Defaulting to {}".format(e, ct.DEFAULT_GENESYS_EPOCH_DATE), color='r')
      genesis_epoch_date_env = ct.DEFAULT_GENESYS_EPOCH_DATE
    self.__genesis_date_str = genesis_epoch_date_env
    self.__genesis_date = self.log.str_to_date(self.__genesis_date_str).replace(tzinfo=timezone.utc)
    
    self.__node_alert_interval = self.__epoch_interval_seconds    
    
    _FULL_DATA_TEMPLATE_EXTRA[ct.EE_GENESIS_EPOCH_DATE_KEY] = self.__genesis_date_str
    _FULL_DATA_TEMPLATE_EXTRA[ct.BASE_CT.EE_EPOCH_INTERVALS_KEY] = self.__epoch_intervals
    _FULL_DATA_TEMPLATE_EXTRA[ct.BASE_CT.EE_EPOCH_INTERVAL_SECONDS_KEY] = self.__epoch_interval_seconds
    
    return


  def _set_dbg_date(self, debug_date):
    """
    Is a str is given the date is assumed to be UTC based.
    """
    if debug_date is not None:
      if isinstance(debug_date, str):
        # this is correct and you are supposed to use a UTC based date string
        debug_date = self.log.str_to_date(debug_date).replace(tzinfo=timezone.utc)
    self._debug_date = debug_date
    return


  def P(self, msg, **kwargs):
    self.log.P('[EPM] ' + msg, **kwargs)
    return


  def start_timer(self, name):
    self.log.start_timer(name, section='epoch')
    return
  
  def stop_timer(self, name):
    self.log.stop_timer(name, section='epoch')
    return
  
  def __map_eth_to_internal(self, node_addr):
    eth_node_addr = self.owner.node_address_to_eth_address(node_addr)
    self.__eth_to_node[eth_node_addr] = node_addr
    self.__eth_mapped_nodes.add(node_addr)
    return eth_node_addr

  def __compute_eth_to_internal(self):
    """
    Map the ETH address of every known node that is not mapped yet.

    Each conversion hashes the node key, so already mapped nodes are skipped: a
    lookup of an address that no known node has (an offline oracle, for example)
    must not convert the whole network again on every call.
    """
    if not hasattr(self.owner, "node_address_to_eth_address"):
      return
    for node_addr in list(self.__data.keys()):
      if node_addr not in self.__eth_mapped_nodes:
        self.__map_eth_to_internal(node_addr)
    return
  
  def eth_to_internal(self, eth_node_addr):
    result = self.__eth_to_node.get(eth_node_addr, None)
    if result is None:
      # map nodes added since the last lookup
      self.__compute_eth_to_internal()
      result = self.__eth_to_node.get(eth_node_addr, None)
    return result
  
  def get_node_name(self, node_addr):
    """ 
    Given a node address, returns the name of the node.
    """
    return self.owner.network_node_eeid(node_addr)
  
  def __get_max_hb_per_epoch(self):
    max_hb = 0
    addr = self.owner.node_addr
    eeid = self.owner.node_name
    interval = self.owner.network_node_hb_interval(addr=addr)
    if interval is None:
      raise ValueError("Heartbeat interval not found for node: {} ({})".format(addr, eeid))
    nr_hb = 24 * 3600 // interval
    return nr_hb
  
  
  def __debug_status(self):
    if self.__debug:
      self.get_stats(display=True)
    #endif debug
    return
  
  
  def __trim_history(self, trimmable_type=(list, tuple, deque)):
    for full_data_key in _FULL_DATA_TEMPLATE_EXTRA:
      data = self.__full_data[full_data_key]
      is_trimable = isinstance(data, trimmable_type)
      if is_trimable:
        data_len = len(data)
        if data_len > SYNC_HISTORY_SIZE:
          self.__full_data[full_data_key] = self.__full_data[full_data_key][-SYNC_HISTORY_SIZE:]
      else:
        if full_data_key not in self.__full_data:
          self.__full_data[full_data_key] = _FULL_DATA_TEMPLATE_EXTRA[full_data_key] 
    return


  def __mark_signature_snapshot_dirty(self, epoch):
    """
    Mark one epoch signature snapshot as needing refresh before save.

    Parameters
    ----------
    epoch : int or None
      Epoch whose signature-related persistence fields changed.
    """
    if epoch is not None:
      self._dirty_signature_epochs.add(epoch)
    return

  def __initialize_signature_save_cache(self):
    """
    Seed the detached signature-save caches from the live full-data maps.

    Returns
    -------
    None
    """
    signatures = self.__full_data.get(SYNC_SIGNATURES, {})
    agreement_cid = self.__full_data.get(SYNC_AGREEMENT_CID, {})
    signatures_cid = self.__full_data.get(SYNC_SIGNATURES_CID, {})
    self._save_cache_signatures = {
      epoch: dict(epoch_signatures or {})
      for epoch, epoch_signatures in signatures.items()
    }
    self._save_cache_agreement_cid = dict(agreement_cid)
    self._save_cache_signatures_cid = dict(signatures_cid)
    self._dirty_signature_epochs = set()
    return

  def __refresh_signature_save_cache_locked(self):
    """
    Refresh detached signature-save caches only for epochs changed since the
    previous save snapshot.

    Returns
    -------
    None
    """
    dirty_epochs = set(self._dirty_signature_epochs)
    if len(dirty_epochs) == 0:
      return
    signatures = self.__full_data.get(SYNC_SIGNATURES, {})
    agreement_cid = self.__full_data.get(SYNC_AGREEMENT_CID, {})
    signatures_cid = self.__full_data.get(SYNC_SIGNATURES_CID, {})
    for epoch in dirty_epochs:
      epoch_signatures = signatures.get(epoch)
      if epoch_signatures is None:
        self._save_cache_signatures.pop(epoch, None)
      else:
        self._save_cache_signatures[epoch] = dict(epoch_signatures)
      if epoch in agreement_cid:
        self._save_cache_agreement_cid[epoch] = agreement_cid[epoch]
      else:
        self._save_cache_agreement_cid.pop(epoch, None)
      if epoch in signatures_cid:
        self._save_cache_signatures_cid[epoch] = signatures_cid[epoch]
      else:
        self._save_cache_signatures_cid.pop(epoch, None)
    self._dirty_signature_epochs.difference_update(dirty_epochs)
    return

  def __snapshot_node_state_for_save(self, node_state):
    """
    Build a detached per-node snapshot suitable for persistence.

    Parameters
    ----------
    node_state : dict
      Live node state from ``self.__data``.

    Returns
    -------
    dict
      Detached node-state copy preserving the on-disk schema.
    """
    current_epoch = node_state.get(EPCT.CURRENT_EPOCH, {})
    last_epoch = node_state.get(EPCT.LAST_EPOCH, {})
    return {
      EPCT.NAME: node_state.get(EPCT.NAME),
      EPCT.EPOCHS: defaultdict(int, node_state.get(EPCT.EPOCHS, {})),
      EPCT.LOCAL_EPOCHS: defaultdict(int, node_state.get(EPCT.LOCAL_EPOCHS, {})),
      EPCT.ALERTS: node_state.get(EPCT.ALERTS, 0),
      EPCT.LAST_ALERT_TS: node_state.get(EPCT.LAST_ALERT_TS, 0),
      EPCT.FIRST_SEEN: node_state.get(EPCT.FIRST_SEEN),
      EPCT.LAST_SEEN: node_state.get(EPCT.LAST_SEEN),
      EPCT.LAST_EPOCH_RESTARTS: list(node_state.get(EPCT.LAST_EPOCH_RESTARTS, [])),
      EPCT.CURR_AVAIL_SECONDS: node_state.get(EPCT.CURR_AVAIL_SECONDS, 0),
      EPCT.CURR_SEGMENT_START: node_state.get(EPCT.CURR_SEGMENT_START),
      EPCT.CURR_LAST_HB: node_state.get(EPCT.CURR_LAST_HB),
      EPCT.CURR_BAD_GAPS: node_state.get(EPCT.CURR_BAD_GAPS, 0),
      EPCT.CURR_GAP_ERRORS: deque(node_state.get(EPCT.CURR_GAP_ERRORS, []), maxlen=CURR_GAP_ERRORS_MAXLEN),
      EPCT.CURR_NEEDS_RECALC: node_state.get(EPCT.CURR_NEEDS_RECALC, False),
      EPCT.CURRENT_EPOCH: {
        EPCT.ID: current_epoch.get(EPCT.ID),
        EPCT.HB_TIMESTAMPS: set(current_epoch.get(EPCT.HB_TIMESTAMPS, set())),
      },
      EPCT.LAST_EPOCH: {
        EPCT.ID: last_epoch.get(EPCT.ID),
        EPCT.HB_TIMESTAMPS: set(last_epoch.get(EPCT.HB_TIMESTAMPS, set())),
      },
    }

  def __snapshot_full_data_for_save(self, with_lock=True):
    """
    Capture a detached epochs-status payload for persistence.

    Parameters
    ----------
    with_lock : bool, optional
      When True, acquire ``EPOCHMON_MUTEX`` internally. Use False only when
      the caller already holds that mutex.

    Returns
    -------
    tuple[dict, int, int]
      Detached payload matching the on-disk ``epochs_status.pkl`` schema and
      the number of signature epochs that were dirty before the incremental
      signature-save cache refresh, and the local save generation.
    """
    def _build_snapshot():
      self.P(f"{self.__class__.__name__} saving epochs status for {len(self.__data)} nodes...")
      self.__full_data[SYNC_SAVES_TS].append(self.date_to_str())
      self.__full_data[SYNC_SAVES_EP].append(self.__current_epoch)
      self.__trim_history()
      dirty_signature_epochs = len(self._dirty_signature_epochs)
      self.__refresh_signature_save_cache_locked()
      snapshot = {
        SYNC_NODES: {
          node_addr: self.__snapshot_node_state_for_save(node_state)
          for node_addr, node_state in self.__data.items()
        },
        SYNC_SIGNATURES: dict(self._save_cache_signatures),
        SYNC_AGREEMENT_CID: dict(self._save_cache_agreement_cid),
        SYNC_SIGNATURES_CID: dict(self._save_cache_signatures_cid),
      }
      for key, value in self.__full_data.items():
        if key in [SYNC_NODES, SYNC_SIGNATURES, SYNC_AGREEMENT_CID, SYNC_SIGNATURES_CID]:
          continue
        snapshot[key] = deepcopy(value)
      self.__save_generation += 1  # Assign order before releasing the snapshot mutex.
      return snapshot, dirty_signature_epochs, self.__save_generation

    if with_lock:
      with self.log.managed_lock_resource(EPOCHMON_MUTEX):
        return _build_snapshot()
    return _build_snapshot()

  def __persist_full_data_snapshot(self, snapshot, generation):
    """Write a detached snapshot unless a newer generation reached disk first.

    A periodic save can release the epoch mutex before rollover and reach disk
    after the rollover save. Serialize writers outside the epoch mutex.

    Parameters
    ----------
    snapshot : dict
      Detached epochs state matching the existing pickle format.
    generation : int
      Local capture order assigned under the epoch mutex.

    Returns
    -------
    bool
      True if the atomic writer installed this snapshot on disk.

    Examples
    --------
    An older paused writer returns False after a rollover writer completes.
    """
    with self.__persist_lock:
      if generation <= self.__last_persisted_generation:
        return False  # The newer snapshot already represents this state.
      try:
        writer = self.log.save_pickle_to_data
        parameters = signature(writer).parameters  # Earlier drafts have the same SDK version but a different writer.
        if "raise_on_error" in parameters or any(p.kind == Parameter.VAR_KEYWORD for p in parameters.values()):
          writer(data=snapshot, fn=FN_NAME, subfolder_path=FN_SUBFOLDER, raise_on_error=True)
        else:
          self.__write_with_legacy_pickle_api(writer, snapshot)
      except Exception as exc:
        self.P(f"Could not persist epochs snapshot {generation} ({type(exc).__name__}): {exc}", color="r")
        return False  # Leave the last successful generation eligible as the recovery baseline.
      self.__last_persisted_generation = generation
      return True

  def __write_with_legacy_pickle_api(self, writer, snapshot):
    """Install a snapshot through an SDK writer that returns its target path on failure.

    Parameters
    ----------
    writer : callable
      The earlier SDK's bound save_pickle_to_data method.
    snapshot : dict
      Detached state in the existing epoch pickle format.

    Returns
    -------
    None
      A successful return confirms that the new file replaced the target.

    Examples
    --------
    During a rolling upgrade an old SDK can still persist the closed epoch.
    """
    # The old SDK produces this unique sibling only after completing its own atomic save.
    staged = writer(data=snapshot, fn=f"{FN_NAME}.{uuid.uuid4().hex}.stage", subfolder_path=FN_SUBFOLDER)
    directory = os.path.dirname(staged)
    try:
      os.replace(staged, os.path.join(directory, FN_NAME))  # A false success from the old writer raises here.
    finally:
      try:
        os.unlink(staged)  # Clean up a successful staging write whose final rename failed.
      except FileNotFoundError:
        pass
    try:
      descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
      try:
        os.fsync(descriptor)  # Persist the final directory entry on filesystems supporting directory sync.
      finally:
        os.close(descriptor)
    except OSError:
      pass  # Match the SDK's best-effort directory sync on platforms that cannot open a directory.

  def save_status(self):
    """
    Persist the current epochs status using a detached save snapshot.

    Notes
    -----
    This public save entrypoint acquires ``EPOCHMON_MUTEX`` only for the
    snapshot-building phase. The detached snapshot is then written to disk
    outside the mutex, and the completion log includes both total elapsed time
    and the time spent building the locked snapshot.

    Returns
    -------
    None
    """
    save_start = time()
    lock_start = time()
    snapshot, dirty_signature_epochs, generation = self.__snapshot_full_data_for_save(with_lock=True)
    lock_elapsed = time() - lock_start
    if not self.__persist_full_data_snapshot(snapshot, generation):
      return  # A newer snapshot reached disk or the writer already reported the failure.
    elapsed = time() - save_start
    self.P(
      "Epochs status saved in {:.2f} seconds (epochmon_mutex={:.4f}s, dirty_signature_epochs={})".format(
        elapsed, lock_elapsed, dirty_signature_epochs
      )
    )
    return

      
  def _load_status(self):
    """
    Load previously persisted epoch state during manager initialization.

    Notes
    -----
    This method runs only during class initialization. It reloads the status
    previously saved to disk by :meth:`save_status`, which is itself triggered
    from the epoch-closing flow. In practice, durability is periodic and is
    normally driven by the ``net_mon_01`` save path rather than by every
    heartbeat, so persistence usually captures the state at epoch boundaries,
    after current-heartbeat timestamps have been folded into epoch history.

    As a result, if a node restarts during an epoch, the reloaded state comes
    from the last completed save point rather than from the in-progress epoch.
    The current epoch data is therefore lost on restart and the node should not
    continue acting as a validator for that partially observed epoch. This is a
    deliberate safety property that reduces fraud risk.

    Trusted-node deployments that need mid-epoch continuity would require a
    separate save-and-reload procedure designed specifically for that trust
    model. That behavior is intentionally outside the default runtime path.

    Returns
    -------
    bool
      True when a previous epochs-status payload was loaded successfully,
      otherwise False.
    """
    result = False
    exists = self.log.get_data_file(FN_FULL) is not None
    last_epoch_save = None
    if exists:
      self.P("Previous epochs state found. Current oracle era specs:\n{}".format(
        json.dumps(self.get_era_specs(), indent=2)
      ))
      max_retries = 5
      cnt_retries = 0
      sleep_seconds = 1
      _full_data = None
      while cnt_retries < max_retries and _full_data is None:
        self.P(f"Attempting to load epochs status from {FN_FULL} [{cnt_retries + 1}/{max_retries}]")
        _full_data = self.log.load_pickle_from_data(
          fn=FN_NAME,
          subfolder_path=FN_SUBFOLDER
        )
        if _full_data is None:
          to_retry = cnt_retries < max_retries - 1
          retrying_str = f"Retrying in {sleep_seconds} seconds..." if to_retry else "Giving up."
          self.P(f"Error loading epochs status from {FN_FULL}. {retrying_str}", color='r')
          cnt_retries += 1
          if to_retry:
            sleep(sleep_seconds)
        else:
          self.P(f"Successfully loaded epochs status from {FN_FULL}", color='g')
      # endwhile retries
      if _full_data is not None:
        missing_fields = False
        try:
          # This is retrieved in order to close the epoch in which the last saved happened if needed.
          epochs_of_last_saves = _full_data.get(SYNC_SAVES_EP) or []
          if len(epochs_of_last_saves) > 0:
            last_epoch_save = epochs_of_last_saves[-1]
          # endif epochs of last saves
          dct_to_display = {k: v for k, v in _full_data.items() if k not in [SYNC_NODES, SYNC_SIGNATURES]}
          self.P("Loaded epochs status with {} (current={}) nodes and specs:\n{}".format(
            len(_full_data.get(SYNC_NODES, [])),len(self.__data), json.dumps(dct_to_display, indent=2)
          ))
          for field in _FULL_DATA_MANDATORY_FIELDS:
            if field not in _full_data:
              missing_fields = True
              self.P(f"Missing mandatory field: {field}", color='r')
            # endif field not present
          # endfor mandatory fields
        except Exception as e:
          self.P(f"Error loading epochs status: {e}\n", color='r')
          missing_fields = True
        # end try-except
        if missing_fields:
          # old format
          self.P("Attempting to load old epochs status format. Dropping data", color='r')
          self.__full_data = {
            SYNC_NODES : self.__data,
            SYNC_LAST_EPOCH : INITIAL_SYNC_EPOCH,
          }
        else:
          # new format
          loaded_genesis_date = _full_data.get(ct.EE_GENESIS_EPOCH_DATE_KEY, self.__genesis_date_str)
          loaded_intervals = _full_data.get(ct.BASE_CT.EE_EPOCH_INTERVALS_KEY, self.__epoch_intervals)
          loaded_interval_seconds = _full_data.get(ct.BASE_CT.EE_EPOCH_INTERVAL_SECONDS_KEY, self.__epoch_interval_seconds)
          if (
            loaded_genesis_date != self.__genesis_date_str or
            loaded_intervals != self.__epoch_intervals or
            loaded_interval_seconds != self.__epoch_interval_seconds
          ):
            self.P(
              f"Wrong epoch conf: {loaded_genesis_date}, {loaded_intervals}, {loaded_interval_seconds} vs {self.__genesis_date_str}, {self.__epoch_intervals}, {self.__epoch_interval_seconds}", 
              color='r', boxed=True,
            )
          else:
            # loaded data is full data
            self.__full_data = _full_data
            self.__data = _full_data[SYNC_NODES]
        # end if using new format

        # This is for the third version of the format and is done in this way
        # for maintaining backward compatibility
        # The only difference between second and third format is the following:
        # - the second format had a list of signatures for each availability value from every epoch of every node
        # - the third format has a dictionary of signatures for each epoch aggregated availabilities, thus the data
        # is no longer in the individual node data but in the full data
        self.__full_data[SYNC_SIGNATURES] = self.__full_data.get(SYNC_SIGNATURES, defaultdict(dict))
        self.__full_data[SYNC_AGREEMENT_CID] = self.__full_data.get(SYNC_AGREEMENT_CID, {})
        self.__full_data[SYNC_SIGNATURES_CID] = self.__full_data.get(SYNC_SIGNATURES_CID, {})
        for node_address, node_data in self.__data.items():
          if EPCT.SIGNATURES in node_data:
            node_data.pop(EPCT.SIGNATURES)
          # endif node_data contains key from old format
        # endfor node data
        result = True
      else:
        self.P("Error loading epochs status.", color='r')
    else:
      self.P(f"No previous epochs status found in {FN_FULL}.", color='r')

    # Retrieved in case of a restart right before the epoch change.
    self.__current_epoch = last_epoch_save
    self.__add_empty_fields()
    self.__compute_eth_to_internal()
    if result:
      self.__full_data[SYNC_RELOADS].append(self.date_to_str())
      self.P(f"Epochs status loaded with {len(self.__data)} nodes", boxed=True)
    #endif exists
    # TODO: further review if this can call maybe_close_epoch
    #  At first inspection it seems there is no issue.
    self.maybe_update_cached_data(force=True)
    self.__debug_status()
    return result

  def __add_empty_fields(self):
    """
    Add missing fields to the loaded data structure.

    This method backfills per-node fields using deep copies of template values
    to avoid sharing mutable state across nodes.

    Returns
    -------
    None
    """
    for node_addr in self.__data:
      for key in _NODE_TEMPLATE:
        if key not in self.__data[node_addr]:
          self.__data[node_addr][key] = deepcopy(_NODE_TEMPLATE[key])

    if SYNC_NODES not in self.__full_data:
      self.__full_data[SYNC_NODES] = self.__data
          
    template2 = deepcopy(_FULL_DATA_TEMPLATE_EXTRA)  # here we load the epoch specs
    for full_data_key in template2:
      if full_data_key not in self.__full_data:
        self.__full_data[full_data_key] = template2[full_data_key]
    return

  def __ensure_current_node_registered(self):
    """
    Ensure the runtime owner node exists in the loaded epochs state.

    Persisted snapshots can legitimately omit the current node, for example when
    a cache directory is reused across node identities or when the current node
    has not yet emitted persisted epoch state. Startup flows still expect the
    owner node to exist before ``maybe_close_epoch`` runs, so backfill a fresh
    runtime template instead of crashing on missing-key access.

    Returns
    -------
    bool
      True when a runtime node entry was created, otherwise False.
    """
    node_addr = getattr(self.owner, "node_addr", None)
    if not node_addr or node_addr in self.__data:
      return False

    self.P(
      "Current node {} missing from persisted epochs state. Initializing fresh runtime entry.".format(node_addr),
      color='y',
    )
    self.__initialize_new_node(node_addr)
    self.__full_data[SYNC_NODES] = self.__data
    return True

  def get_epoch_id(self, date : any):
    """
    Given a date as string or datetime, returns the epoch id - ie the number of days since 
    the genesis epoch.

    Parameters
    ----------
    date : str or date
      The date as string that will be converted to epoch id.
    """
    if isinstance(date, str):
      # remove milliseconds from string
      date = date.split('.')[0]
      date = self.log.str_to_date(date)
      # again this is correct to replace in order to have a timezone aware date
      # and not consider the local timezone. the `date` string naive should be UTC offsetted
      date = date.replace(tzinfo=timezone.utc) 
    # compute difference between date and self.__genesis_date in seconds
    elapsed_seconds = (date - self.__genesis_date).total_seconds()
    
    # the epoch id starts from 0 - the genesis epoch
    # the epoch id is the number of days since the genesis epoch
    # # TODO: change this if we move to start-from-one offset by adding +1
    # OBS: epoch always ends at AB:CD:59 no matter what 
    epoch_id = int(elapsed_seconds / self.epoch_length) 
    return epoch_id
  
  def epoch_to_date(self, epoch_id=None):
    """
    Given an epoch id, returns the date as string.

    Parameters
    ----------
    epoch_id : int
      the epoch id
    """
    if epoch_id is None:
      epoch_id = self.get_time_epoch()
    # TODO: change this if we move to start-from-one offset with (epoch_id - 1)
    date = self.__genesis_date + timedelta(seconds=(epoch_id * self.epoch_length))
    str_date = datetime.strftime(date, format="%Y-%m-%d %H:%M:%S")
    return str_date
  
  def date_to_str(self, date : datetime = None, move_to_utc : bool = False):
    """
    Converts a date to string.
    """
    if date is None:
      date = self.get_current_date()
    if move_to_utc:
      # as you pass a date with timezone info, the conversion to UTC is done by astimezone
      # and then the date is converted to string
      date = date.astimezone(timezone.utc)
    return datetime.strftime(date, format=ct.HB.TIMESTAMP_FORMAT_SHORT)
  
    
  
  def get_current_date(self):
    if self._debug_date is not None:
      return self._debug_date
    else:
      # we convert local time to UTC time
      return datetime.now(timezone.utc)
        
  def get_time_epoch(self):
    """
    Returns the current epoch id.
    """
    return self.get_epoch_id(self.get_current_date())
  
  def get_current_epoch(self):
    """
    Returns the current epoch id using `get_time_epoch`.
    """
    return self.get_time_epoch()
  
  
  def get_hb_utc(self, hb):
    """
    Generates a datetime object from a heartbeat and returns the UTC datetime.
    
    The algorithm is as follows:
    - get the remote timestamp from the heartbeat
    - get the remote timezone from the heartbeat
    - convert the remote timestamp to a datetime object
    - convert the remote datetime to UTC datetime by subtracting the offset hours
    - return the UTC datetime
    
    TODO:
    - add a check for the timezone format
    - add a check for the timestamp format    
    

    Parameters
    ----------
    hb : dict
      the hb object

    Returns
    -------
    datetime.datetime
    """
    ts = hb[ct.PAYLOAD_DATA.EE_TIMESTAMP]
    tz = hb.get(ct.PAYLOAD_DATA.EE_TIMEZONE, "UTC+0")        
    remote_datetime = datetime.strptime(ts, ct.HB.TIMESTAMP_FORMAT)
    offset_hours = int(tz.replace("UTC", ""))
    utc_datetime = remote_datetime - timedelta(hours=offset_hours)
    # the utc_datetime is naive so we need to add the timezone info
    utc_datetime = utc_datetime.replace(tzinfo=timezone.utc)
    return utc_datetime
  
  
  
  def __reset_timestamps(self, node_addr):
    """
    Resets the current epoch timestamps for a node.

    Parameters
    ----------
    node_addr : str
      The node address.
    """
    # Only the manager owns these live records; diagnostic and persistence views are detached.
    self.__data[node_addr][EPCT.LAST_EPOCH] = self.__data[node_addr][EPCT.CURRENT_EPOCH]
    # Heartbeats for the new epoch receive a distinct record and timestamp set.
    self.__data[node_addr][EPCT.CURRENT_EPOCH] = {EPCT.HB_TIMESTAMPS: set(), EPCT.ID: self.get_time_epoch()}
    self.__data[node_addr][EPCT.CURR_AVAIL_SECONDS] = 0
    self.__data[node_addr][EPCT.CURR_SEGMENT_START] = None
    self.__data[node_addr][EPCT.CURR_LAST_HB] = None
    self.__data[node_addr][EPCT.CURR_BAD_GAPS] = 0
    self.__data[node_addr][EPCT.CURR_GAP_ERRORS] = deque(maxlen=CURR_GAP_ERRORS_MAXLEN)
    self.__data[node_addr][EPCT.CURR_NEEDS_RECALC] = False
    return


  def __reset_all_timestamps(self):
    for node_addr in self.__data:
      self.__reset_timestamps(node_addr)
    return
  
  # FIXME: this method does not work as expected
  def __calculate_avail_seconds(
    self, timestamps, 
    time_between_heartbeats=10, extra_logs=False,
  ):
    """
    Calculate availability in seconds based on heartbeat timestamps.

    Parameters
    ----------
    timestamps : list of datetime
      Sorted timestamps for the current epoch.

    time_between_heartbeats : int
      Expected time between heartbeats in seconds.

    extra_logs : bool
      If True, additional logging is performed.

    Returns
    -------
    int
      Availability duration in seconds.
    """
    avail_seconds = 0
    nr_timestamps = len(timestamps)
    
    # need at least 2 hb timestamps to compute an interval 
    if nr_timestamps <= 1:
      return 0

    start_timestamp = timestamps[0]
    end_timestamp = timestamps[0]
    deltas = []
    errors = []
    for i in range(1, nr_timestamps):
      # timestams should and must be sorted and in the same epoch
      delta = (timestamps[i] - timestamps[i - 1]).total_seconds()
      deltas.append(delta)
      # the delta between timestamps is bigger than the max heartbeat interval
      # or less than half the heartbeat interval (ignore same heartbeat)
      # TODO(AID): how can a heartbeat be sent more than once? A: It can if to QoS is 1
      # TODO: detect fraud mechanism (someone spams with heartbeats)
      if delta > (time_between_heartbeats + 5) or delta < (time_between_heartbeats / 2):
        # this gets triggered when the delta is too big or too small so last interval 
        # is considered invalid thus we compute up-to-last-valid interval availability
        # (ended with the last set of end_timestamp as end of interval
        avail_seconds += (end_timestamp - start_timestamp).total_seconds()
        start_timestamp = timestamps[i]
        # Check if a heartbeat was duplicated or if there is a gap, and log it as an error for later analysis.
        # Should not be necessary due to the duplicate check in register_data, but is kept for safety.
        if delta > 0:
          errors.append((timestamps[i-1], timestamps[i]))
        # endif heartbeat not duplicated
      # endif delta

      # change the end of the current interval
      end_timestamp = timestamps[i]
    #endfor each hb timestamp

    # add the last interval length
    avail_seconds += (end_timestamp - start_timestamp).total_seconds()
    if extra_logs:
      errors = sorted(errors, key=lambda x: (x[1] - x[0]).total_seconds(), reverse=True)
      total = sum((x[1] - x[0]).total_seconds() for x in errors)
      lst_str_errors = [(str(x[0]), str(x[1]), round((x[1] - x[0]).total_seconds(), 1)) for x in errors]
      min_delta = np.min(deltas)
      max_delta = np.max(deltas)
      avg_delta = np.mean(deltas)
      self.P("Hb delta check min: {:.2f}s, max: {:.2f}s, avg: {:.2f}s. List of errors (total {}s in {} periods):\n{}".format(
        min_delta, max_delta, avg_delta, 
        total, len(errors), 
        json.dumps(lst_str_errors, indent=2)
      ))
    return avail_seconds


  def __update_availability_accumulator(
    self, node_addr, hb_timestamp,
    time_between_heartbeats=10,
  ):
    """
    Incrementally update the current-epoch availability accumulator.

    This mirrors the thresholds used in `__calculate_avail_seconds` for compatibility.
    NOTE: we keep the same time_between_heartbeats default (10s) to preserve behavior;
    a per-node heartbeat interval (e.g., owner.network_node_hb_interval) could be used
    in the future but is intentionally not introduced here to avoid behavior changes.

    Parameters
    ----------
    node_addr : str
      Node address.
    hb_timestamp : datetime
      Heartbeat timestamp (UTC).
    time_between_heartbeats : int
      Expected time between heartbeats in seconds.

    Returns
    -------
    None
    """
    node_data = self.__data[node_addr]
    last_hb = node_data.get(EPCT.CURR_LAST_HB)
    if last_hb is None:
      node_data[EPCT.CURR_SEGMENT_START] = hb_timestamp
      node_data[EPCT.CURR_LAST_HB] = hb_timestamp
      return

    if hb_timestamp < last_hb:
      # Out-of-order heartbeat; keep timestamps for later recompute.
      node_data[EPCT.CURR_NEEDS_RECALC] = True
      return

    delta = (hb_timestamp - last_hb).total_seconds()
    if delta > (time_between_heartbeats + 5) or delta < (time_between_heartbeats / 2):
      segment_start = node_data.get(EPCT.CURR_SEGMENT_START)
      if segment_start is not None:
        node_data[EPCT.CURR_AVAIL_SECONDS] += (last_hb - segment_start).total_seconds()
      node_data[EPCT.CURR_SEGMENT_START] = hb_timestamp
      # Check if a heartbeat was duplicated or if there is a gap, and log it as an error for later analysis.
      # In case of duplication there is no need to log the error as it does not impact availability,
      # but in case of a gap it is important to log it for later analysis and debugging.
      # Should not be necessary due to the duplicate check in register_data, but is kept for safety.
      if delta > 0:
        node_data[EPCT.CURR_BAD_GAPS] += 1
        node_data[EPCT.CURR_GAP_ERRORS].append((last_hb, hb_timestamp))
      # endif delta

    node_data[EPCT.CURR_LAST_HB] = hb_timestamp
    return


  def __get_accumulated_avail_seconds(self, node_addr):
    """
    Return availability seconds from the accumulator for the current epoch.

    This finalizes the last open segment if present.

    Parameters
    ----------
    node_addr : str
      Node address.

    Returns
    -------
    float
      Availability duration in seconds.
    """
    node_data = self.__data[node_addr]
    avail_seconds = node_data.get(EPCT.CURR_AVAIL_SECONDS, 0)
    segment_start = node_data.get(EPCT.CURR_SEGMENT_START)
    last_hb = node_data.get(EPCT.CURR_LAST_HB)
    if segment_start is not None and last_hb is not None and last_hb >= segment_start:
      avail_seconds += (last_hb - segment_start).total_seconds()
    return avail_seconds


  def __calc_node_avail_seconds(
    self, node_addr, 
    time_between_heartbeats=10, return_timestamps=False,
    extra_logs=False,
  ):
    if node_addr not in self.__data:
      self.__initialize_new_node(node_addr)
    # endif

    node_data = self.__data[node_addr]
    current_epoch_data = node_data[EPCT.CURRENT_EPOCH]
    timestamps = current_epoch_data[EPCT.HB_TIMESTAMPS]
    current_epoch = current_epoch_data[EPCT.ID]
    lst_timestamps = sorted(list(timestamps))
    avail_seconds = self.__calculate_avail_seconds(
      lst_timestamps, time_between_heartbeats=time_between_heartbeats,
      extra_logs=extra_logs,
    )
    if return_timestamps:
      return avail_seconds, lst_timestamps, current_epoch
    return avail_seconds
    
  def get_current_epoch_availability(
      self, node_addr=None, time_between_heartbeats=10,
      scale_to_epoch_length=False, return_absolute=False,
      return_max=False
  ):
    """
    Returns the current epoch availability for a node as a percentage of the maximum possible availability.
    Parameters
    ----------
    node_addr : str, optional
      The node address. If None, the current node address is used.
    time_between_heartbeats : int, optional
      The time between heartbeats in seconds. Default is 10 seconds.
    scale_to_epoch_length : bool, optional
      If True, the availability is scaled to the epoch length.
      Otherwise, it is calculated as a percentage of the maximum possible availability from the epoch start.
      Default is False.
    return_absolute : bool, optional
      If True, the absolute availability value in seconds is returned instead of the percentage.
      Default is False.
    return_max : bool, optional
      If True, the maximum possible availability is returned alongside the availability.
      Default is False.

    Returns
    -------
    availability : float or None
      The availability as a percentage of the maximum possible availability from the epoch start.
      If the node address is not found, returns None.
    max_availability : float or None [Only if return_max is True]
      The maximum possible availability in seconds for the current epoch.
    """
    # TODO: change this if we move to start-from-one offset
    epoch_start = self.__genesis_date + timedelta(
      seconds=(self.epoch_length * self.get_time_epoch()) # -1 if 1st epoch is genesis + length
    )
    seconds_from_epoch_start = (self.get_current_date() - epoch_start).seconds
    max_availability = self.epoch_length if scale_to_epoch_length else seconds_from_epoch_start

    if node_addr is None:
      node_addr = self.owner.node_addr
    # if node not seen yet, return None
    if node_addr not in self.__data:
      return None if not return_max else (None, None)
    # endif node_addr not in data
    avail_seconds = self.__calc_node_avail_seconds(
      node_addr, 
      time_between_heartbeats=time_between_heartbeats
    )
    if max_availability == 0:
      prc_available = 0
    else:
      prc_available = round(avail_seconds / max_availability, 4)
    # endif max_availability == 0
    result = prc_available if not return_absolute else avail_seconds
    return result if not return_max else (result, max_availability)

  def get_current_epoch_start(self, current_epoch=None):
    """
    Returns the start date of the current epoch.
    The start date is computed as the genesis date plus the epoch length multiplied by the current epoch id.

    Parameters
    ----------
    current_epoch : int, optional
        The current epoch id. If None, the current epoch id is used.

    Returns
    -------
    datetime.datetime
        The start date of the current epoch.
    """
    if current_epoch is None:
      current_epoch = self.get_time_epoch()
    return self.__genesis_date + timedelta(seconds=(self.epoch_length * current_epoch))

  def get_current_epoch_end(self, current_epoch=None):
    """
    Returns the end date of the current epoch.
    The end date is computed as the start date of the current epoch plus the epoch length.

    Parameters
    ----------
    current_epoch : int, optional
        The current epoch id. If None, the current epoch id is used.

    Returns
    -------
    datetime.datetime
        The end date of the current epoch.
    """
    return self.get_current_epoch_start(current_epoch=current_epoch) + timedelta(seconds=self.epoch_length)

  def __recalculate_current_epoch_for_node(
    self, node_addr, 
    time_between_heartbeats=10, return_msg=False,
    extra_logs=False,
  ):
    """
    Recalculate current-epoch availability for a node.

    Uses the accumulator when safe; falls back to timestamp recompute when
    out-of-order heartbeats are detected.

    Parameters
    ----------
    node_addr : str
      Node address.
    time_between_heartbeats : int
      Expected time between heartbeats in seconds.
    return_msg : bool
      If True, also return a formatted log message.
    extra_logs : bool
      If True, emit extra diagnostic logs.

    Returns
    -------
    tuple
      (availability_ratio, epoch_id) or (availability_ratio, epoch_id, msg, msg_color)
      when return_msg is True.
    """
    if (
      not self.__data[node_addr].get(EPCT.CURR_NEEDS_RECALC, False) and
      self.__data[node_addr].get(EPCT.CURR_LAST_HB) is not None
    ):
      avail_seconds = self.__get_accumulated_avail_seconds(node_addr)
      current_epoch = self.__data[node_addr][EPCT.CURRENT_EPOCH][EPCT.ID]
      lst_timestamps = self.__data[node_addr][EPCT.CURRENT_EPOCH][EPCT.HB_TIMESTAMPS]  # Used only for debug endpoints below.
    else:
      avail_seconds, lst_timestamps, current_epoch = self.__calc_node_avail_seconds(
        node_addr, time_between_heartbeats=time_between_heartbeats,
        return_timestamps=True, extra_logs=extra_logs,
      )
    max_possible = self.epoch_length
    prc_available = round(avail_seconds / max_possible, 4) # DO NOT USE 100% but 1.0 
    record_value = round(prc_available * EPOCH_MAX_VALUE)
    self.__data[node_addr][EPCT.EPOCHS][current_epoch] = record_value
    self.__data[node_addr][EPCT.LOCAL_EPOCHS][current_epoch] = record_value
    self.__mark_cached_data_dirty(node_addr)
    log_msg = None
    log_msg_color = None

    if self.__debug:
      try:
        node_name = self.__data[node_addr][EPCT.NAME]
        node_name = node_name[:8]
        start_date, end_date = None, None
        if len(lst_timestamps) >= 1:
          start_date = self.date_to_str(min(lst_timestamps))
          end_date = self.date_to_str(max(lst_timestamps))
        str_node_addr = node_addr[:8] + '...' + node_addr[-3:]
        log_msg = "{:<8}<{}> avail in ep {}: {} ({:.2f}%) from {} to {}".format(
          node_name, str_node_addr, current_epoch, 
          record_value, prc_available * 100, start_date, end_date
        )
      except Exception as e:
        log_msg = "Error calculating availability for node: {}".format(node_addr)
        log_msg += f"\n{str(e)}"
        log_msg_color = "r"
      if log_msg is not None:
        if return_msg:
          return prc_available, current_epoch, log_msg, log_msg_color
        self.P(log_msg, color=log_msg_color)
      # endif log_msg is not None
    # endif debug
    if return_msg:
      return prc_available, current_epoch, None, None  # Keep the caller's result shape when debug is disabled.
    return prc_available, current_epoch


  def __recalculate_current_epoch_for_all(self):
    """
    This method recalculates the current epoch availability for all nodes using the recorded 
    timestamps.
    
    NOTE: this method should be called after the epoch has changed and the timestamps have been reset 
    within a critical section (mutex) as already done in `maybe_close_epoch`.
    """    
    self.P("Recalculating epoch {} availability for all nodes during epoch {}...".format(
      self.__current_epoch, self.get_time_epoch()
    ))

    # if current node was not 100% available, do not compute availability for other nodes
    self.start_timer('recalc_node_epoch')
    available_prc, current_epoch = self.__recalculate_current_epoch_for_node(
      self.owner.node_addr,
      extra_logs=True, # show issues on SELF
    )
    self.stop_timer('recalc_node_epoch')
    # get the record value for the current node is actually redundant
    record_value = self.__data[self.owner.node_addr][EPCT.EPOCHS][current_epoch]
    
    # we can use available_prc or record_value to check if the current node >= SUPERVISOR_MIN_AVAIL
    # prc = available_prc is the same as record_value / EPOCH_MAX_VALUE
    prc = round(record_value / EPOCH_MAX_VALUE, 4) 
    was_up_throughout_current_epoch = prc >= ct.SUPERVISOR_MIN_AVAIL_PRC

    if not was_up_throughout_current_epoch:
      msg = "Current node was {:.2f}% < {:.0f}%, available in epoch {} and so cannot compute " \
            "availability scores for other nodes".format(
              prc * 100, ct.SUPERVISOR_MIN_AVAIL_PRC * 100, current_epoch
            )
      self.P(msg, color='r')
    else:
      self.start_timer('recalc_all_nodes_epoch')
      logs, logs_colors = [], []
      for node_addr in self.__data:
        self.start_timer('recalc_node_epoch')
        prc_avail, current_epoch, log_msg, log_msg_color = self.__recalculate_current_epoch_for_node(
          node_addr=node_addr,
          return_msg=True, 
          extra_logs=False,
        )
        self.stop_timer('recalc_node_epoch')
        if log_msg is not None:  # A non-debug rollover has no per-node diagnostic text.
          logs.append(log_msg)
          logs_colors.append(log_msg_color)
      self.stop_timer('recalc_all_nodes_epoch')
      all_logs_color = 'r' if 'r' in logs_colors else None
      all_logs_str = f"Recalculated epoch {current_epoch} availability for all nodes:\n\t"
      all_logs_str += '\n\t'.join(logs)
      if logs:
        self.P(all_logs_str, color=all_logs_color)
    # endif current node was not 100% available
    return


  def maybe_close_epoch(self, recalculate_all_nodes=True):
    """Close the current epoch when the wall clock advances to the next one.

    Parameters
    ----------
    recalculate_all_nodes : bool, optional
      Recalculate every cached node at rollover. Set to False for local
      self-heartbeats on nodes that do not receive peer heartbeats.

    Returns
    -------
    int
      The epoch identifier that was just closed, or ``0`` when no epoch change
      was detected.

    Notes
    -----
    The close sequence runs under ``EPOCHMON_MUTEX`` so epoch rollover, live
    state reset, and the detached save snapshot stay consistent with one
    another. The actual persistence happens after the mutex is released, and the
    forced cache refresh remains inside the critical section so readers cannot
    observe a half-rolled epoch view.
    """
    result = 0  # assume no epoch change
    closed_epoch = False
    save_snapshot = None
    with self.log.managed_lock_resource(EPOCHMON_MUTEX):
      current_epoch = self.get_time_epoch()
      if self.__current_epoch is None:
        self.__current_epoch = current_epoch
        self.P("Starting epoch: {}".format(self.__current_epoch))
      elif current_epoch != self.__current_epoch:
        if current_epoch != (self.__current_epoch + 1):
          self.P("Epoch jump detected. Current epoch {} vs Last epoch {}".format(
            current_epoch, self.__current_epoch), color='r'
          )
        self.P("Closing epoch {} at start of epoch {}".format(self.__current_epoch, current_epoch))
        closed_epoch = True
        result = self.__current_epoch
        if recalculate_all_nodes:
          self.__recalculate_current_epoch_for_all()
        else:
          self.start_timer("recalc_node_epoch")
          self.__recalculate_current_epoch_for_node(
            self.owner.node_addr,
            extra_logs=True,
          )
          self.stop_timer("recalc_node_epoch")
        self.P("Starting epoch: {}".format(current_epoch))
        self.__current_epoch = current_epoch 
        self.__reset_all_timestamps()
        save_snapshot, _dirty_signature_epochs, generation = self.__snapshot_full_data_for_save(with_lock=False)
      #endif current epoch is not None
      # This is included in order to ensure that if a parallel process checks the epoch ending
      # it will also wait in case the cache needs to be updated.
      if closed_epoch:
        self.maybe_update_cached_data(force=True, with_lock=False)
    # endwith lock
    if save_snapshot is not None:
      self.__persist_full_data_snapshot(save_snapshot, generation)
    return result


  def get_epoch_of_licensing(self, node_addr):
    """
    Returns the epoch in which a node was associated with its current license.
    Parameters
    ----------
    node_addr : str
      The node address.

    Returns
    -------
    int
      The epoch id.
    """
    # TODO: implement this
    return 1


  def __initialize_new_node(self, node_addr):
    name = self.get_node_name(node_addr)
    name = name[:8]
    node_name = self.get_node_name(node_addr)
    self.__data[node_addr] = _get_node_template(node_name)
    self.__reset_timestamps(node_addr)
    self.__mark_cached_data_dirty(node_addr)
    eth_node_addr = self.__map_eth_to_internal(node_addr)
    self.P("New node {:<8} <{}> / <{}> added to db".format(name, node_addr, eth_node_addr))
    return


  def __register_data(self, node_addr, hb, recalculate_all_nodes):
    """
    Register heartbeat data using the requested epoch rollover scope.

    Parameters
    ----------
    node_addr : str
      Node address.
    hb : dict
      Heartbeat payload dictionary.
    recalculate_all_nodes : bool
      Whether an epoch transition may recalculate cached peer nodes.

    Returns
    -------
    None
    """
    start_proc = time()
    self.maybe_close_epoch(recalculate_all_nodes=recalculate_all_nodes)

    local_epoch = self.get_time_epoch()   
    # maybe first epoch for node_addr
    if node_addr not in self.__data:
      self.__initialize_new_node(node_addr)
    #endif node not in data
    dt_remote_utc = self.get_hb_utc(hb)
    str_date = self.date_to_str(dt_remote_utc)
    if self.__data[node_addr][EPCT.FIRST_SEEN] is None:
      self.__data[node_addr][EPCT.FIRST_SEEN] = str_date
    # check if the hb epoch is the same as the current one
    remote_epoch = self.get_epoch_id(dt_remote_utc)     
    if remote_epoch == local_epoch:
      # the remote epoch is the same as the local epoch so we can register the heartbeat
      with self.log.managed_lock_resource(EPOCHMON_MUTEX):
        # add the heartbeat timestamp for the current epoch
        timestamps_set = self.__data[node_addr][EPCT.CURRENT_EPOCH][EPCT.HB_TIMESTAMPS]
        # Check for duplicated heartbeat timestamps (due to duplicated messages most likely)
        if dt_remote_utc not in timestamps_set:
          timestamps_set.add(dt_remote_utc)
          # LAST_SEEN is only updated on the first time seeing a heartbeat, since
          # a duplicated heartbeat does not mean necessarily that the node is still online.
          self.__data[node_addr][EPCT.LAST_SEEN] = str_date
          self.__update_availability_accumulator(
            node_addr=node_addr,
            hb_timestamp=dt_remote_utc,
            time_between_heartbeats=10,
          )
      # endwith lock
    else:
      self.P("Received heartbeat with invalid epoch {} from node {} on epoch {}".format(
        remote_epoch, node_addr, local_epoch
      ))
    #endif remote epoch is the same as the local epoch
    elapsed = time() - start_proc
    return


  def register_data(self, node_addr, hb):
    """
    Register a received heartbeat for a node in the current epoch.

    Parameters
    ----------
    node_addr : str
      Node address.
    hb : dict
      Heartbeat payload dictionary.

    Returns
    -------
    None
    """
    return self.__register_data(
      node_addr=node_addr,
      hb=hb,
      recalculate_all_nodes=True,
    )


  def register_local_self_data(self, hb):
    """
    Register this node's locally generated heartbeat.

    The owner address is derived internally so callers cannot use this path to
    seed availability for another node. Epoch rollover recalculates only the
    owner because regular nodes may not receive peer heartbeats.

    Parameters
    ----------
    hb : dict
      Canonical local heartbeat payload.

    Returns
    -------
    None
    """
    return self.__register_data(
      node_addr=self.owner.node_addr,
      hb=hb,
      recalculate_all_nodes=False,
    )
  
  
  def get_node_list(self):
    """
    Returns the list of nodes.
    """
    return list(self.__data.keys())
  
  
  def get_node_state(self, node_addr):
    """
    Returns the cached epoch-history view for one node.

    Parameters
    ----------
    node_addr : str
      The node address.

    Returns
    -------
    dict or None
      Compact cached epoch state, or None when the node is not in the cache.
    """
    return self.cached_data.get(node_addr)

  def get_full_node_state(self, node_addr):
    """
    Return a detached full node-state snapshot for debug or diagnostics.

    Parameters
    ----------
    node_addr : str
      The node address.

    Returns
    -------
    dict or None
      Full detached node-state snapshot, or None when the node is unknown.

    Notes
    -----
    This method acquires ``EPOCHMON_MUTEX`` and copies the full live node
    structure. Prefer :meth:`get_node_state` for read-heavy paths and reserve
    this accessor for diagnostics or other low-frequency callers that truly
    need the full runtime fields.
    """
    with self.log.managed_lock_resource(EPOCHMON_MUTEX):
      node_state = self.__data.get(node_addr)
      if node_state is None:
        return None
      return self.__snapshot_node_state_for_save(node_state)
  
  # TODO: Have method like this, only for one epoch,
  #  to reduce complexity!!!!
  #  For < 50 epochs this is not a problem, but for 100+ epochs it will become a problem.
  def get_node_epochs(self, node_addr, autocomplete=True, as_list=False):
    """
    Returns the epochs availability for a node.

    Parameters
    ----------
    node_addr : str
      The node address.
      
    autocomplete : bool
      If True, the epochs are completed with 0 for missing epochs. Defaults to True in order to ensure continuity in the epochs data.
      
    as_list : bool
      If True, the epochs are returned as a list.
    """
    # TODO: Maybe take into consideration the following use-case:
    #  node A was never seen by the serving oracle, but was licensed before the last
    #  faulty epoch.
    dct_state = self.get_node_state(node_addr)
    if dct_state is None:
      return None
    dct_epochs = dct_state[EPCT.EPOCHS]
    current_epoch = self.get_time_epoch()
    epochs = list(range(1, current_epoch))
    if autocomplete or as_list:
      for epoch in epochs:
        if epoch not in dct_epochs:
          dct_epochs[epoch] = 0
    # endif autocomplete

    # Apply faulty epochs if any.
    # In case consensus was not achieved from various reasons after the ending of an epoch
    # all nodes that were licensed during or prior to that epoch will be considered as fully available.
    lst_faulty_epochs = self.get_faulty_epochs()
    epoch_of_licensing = self.get_epoch_of_licensing(node_addr=node_addr)
    lst_faulty_epochs = [x for x in lst_faulty_epochs if x >= epoch_of_licensing]
    for faulty_epoch in lst_faulty_epochs:
      dct_epochs[faulty_epoch] = EPOCH_MAX_VALUE
    # endfor faulty epochs

    lst_result = [dct_epochs.get(x, 0) for x in epochs]
    last_epochs = epochs[-5:]
    dct_last_epochs = {x : dct_epochs.get(x, 0) for x in last_epochs}
    non_zero = sum([1 for x in lst_result if x > 0])
    if self.__debug > 1:
      self.P("get_node_epochs({}), {} non zero, last epochs: {}, epoch of licensing: {}, faulty epochs: {}".format(
        node_addr[:10] +'...' + node_addr[-4:], non_zero, str(dct_last_epochs),
        epoch_of_licensing, lst_faulty_epochs
      ))
    if as_list:
      result = lst_result
    else:
      result = dct_epochs
    return result
  
  
  def get_node_epochs_range(
    self, node_addr,
    start_epoch, end_epoch,
    as_list=False, autocomplete=False,
  ):
    """
    Return epochs availability for a node in a bounded range without mutating history.

    Parameters
    ----------
    node_addr : str
      Node address.
    start_epoch : int
      Start epoch (inclusive).
    end_epoch : int
      End epoch (inclusive).
    as_list : bool
      If True, return a list ordered by epoch.
    autocomplete : bool
      If True, fill missing epochs with 0 within the range.

    Returns
    -------
    dict or list
      Epoch availability map or list for the requested range.
    """
    if start_epoch is None or end_epoch is None:
      return None
    if start_epoch < 1 or end_epoch < start_epoch:
      raise ValueError(f"Invalid epoch range: {start_epoch}..{end_epoch}")
    dct_state = self.get_node_state(node_addr)
    if dct_state is None:
      return None
    dct_epochs = dct_state[EPCT.EPOCHS] or defaultdict(int)
    lst_epochs = list(range(start_epoch, end_epoch + 1))
    if autocomplete:
      result = {x: dct_epochs.get(x, 0) for x in lst_epochs}
    else:
      result = {x: dct_epochs[x] for x in lst_epochs if x in dct_epochs}

    lst_faulty_epochs = self.get_faulty_epochs()
    epoch_of_licensing = self.get_epoch_of_licensing(node_addr=node_addr)
    lst_faulty_epochs = [x for x in lst_faulty_epochs if x >= epoch_of_licensing]
    for faulty_epoch in lst_faulty_epochs:
      if start_epoch <= faulty_epoch <= end_epoch:
        result[faulty_epoch] = EPOCH_MAX_VALUE

    if as_list:
      return [result[x] for x in lst_epochs]
    return result


  def get_node_last_n_epochs(self, node_addr, n=5, autocomplete=True, as_list=False):
    """
    Return availability for the last N completed epochs.

    Parameters
    ----------
    node_addr : str
      Node address.
    n : int
      Number of epochs.
    autocomplete : bool
      If True, fill missing epochs with 0 within the range.
    as_list : bool
      If True, return a list ordered by epoch.

    Returns
    -------
    dict or list
      Epoch availability for the last N epochs.
    """
    last_epoch = self.get_time_epoch() - 1
    start = max(1, last_epoch - n + 1)
    return self.get_node_epochs_range(
      node_addr=node_addr,
      start_epoch=start,
      end_epoch=last_epoch,
      autocomplete=autocomplete,
      as_list=as_list
    )
  
  
  def get_node_epoch(self, node_addr, epoch_id=None, as_percentage=False):
    """
    Return a node's availability for a given epoch.

    Parameters
    ----------
    node_addr : str
      Node address.
      
    epoch_id : int
      Epoch id. Defaults to the last epoch.
    as_percentage : bool
      If True, return a 0..1 float instead of uint8.

    Returns
    -------
    int or float
      Availability for the epoch as uint8 or 0..1 float when as_percentage is True.
    """
    if node_addr not in self.__data:
      return 0
    if epoch_id is None:
      epoch_id = self.get_time_epoch() - 1
    if epoch_id < 1 or epoch_id >= self.get_time_epoch():
      raise ValueError("Invalid epoch requested: {}".format(epoch_id))
    # get the epochs data
    epochs = self.get_node_epochs_range(
      node_addr=node_addr,
      start_epoch=epoch_id, end_epoch=epoch_id,
      autocomplete=True
    )
    if epochs is None:
      return 0
    if as_percentage:
      return round(epochs[epoch_id] / EPOCH_MAX_VALUE, 4)
    return epochs[epoch_id]


  def get_node_previous_epoch(self, node_addr, as_percentage=False):
    """
    Returns the last epoch the node was alive.

    Parameters
    ----------
    node_addr : str
      The node address.
    """
    if node_addr not in self.__data:
      return 0
    last_epoch = self.get_time_epoch() - 1
    return self.get_node_epoch(node_addr, epoch_id=last_epoch, as_percentage=as_percentage)

  
  def get_node_last_epoch(self, node_addr, as_percentage=False):
    """
    Alias for get_node_previous_epoch.
    """
    return self.get_node_previous_epoch(node_addr, as_percentage=as_percentage)  


  def get_self_supervisor_capacity(self, as_float=False, start_epoch=None, end_epoch=None):
    """
    Returns the supervisor capacity for all the epochs
    
    Parameters
    ----------
    
    as_float : bool
      If True, the values are returned as floats. If False, the values are returned as bools
      based on (epochs[epoch] >= SUPERVISOR_MIN_AVAIL_UINT8).
      
    start_epoch : int
      The start epoch. Defaults to 1.
      
    end_epoch : int
      The end epoch. Defaults to the current epoch - 1.
      
    
    """
    start_epoch = start_epoch if isinstance(start_epoch, int) else 1
    end_epoch = end_epoch if isinstance(end_epoch, int) else self.get_time_epoch() - 1
    
    lst_epochs = list(range(start_epoch, end_epoch + 1))
    epochs = self.get_node_epochs_range(
      self.owner.node_addr,
      start_epoch=start_epoch,
      end_epoch=end_epoch,
      as_list=False,
      autocomplete=True,
    ) or defaultdict(int)

    epoch_certainty_scores = {
      # If the epoch availability was obtained through the consensus mechanism, we
      # consider full certainty, otherwise we consider the value obtained from the node.
      epoch: epochs[epoch] if epoch > self.get_last_sync_epoch() else EPOCH_MAX_VALUE
      for epoch in lst_epochs
    }

    result = {
      epoch:
        (certainty_score >= SUPERVISOR_MIN_AVAIL_UINT8) if not as_float else
        (round(certainty_score / EPOCH_MAX_VALUE, 2))
      for epoch, certainty_score in epoch_certainty_scores.items()
    }
    return result
    

  # TODO: maybe replace this with `get_epoch_of_licensing` after implementing
  def get_node_first_epoch(self, node_addr):
    """
    Return the first epoch the node was seen as alive by the current oracle.

    Parameters
    ----------
    node_addr : str
      Node address.

    Returns
    -------
    int
      First epoch id, or -1 if not available.
    """
    if node_addr not in self.__data:
      return -1
    dct_state = self.get_node_state(node_addr)
    epochs_keys = dct_state[EPCT.EPOCHS].keys() if dct_state else []
    return min(epochs_keys) if epochs_keys else -1
  

  def get_era_specs(self):
    """
    This function returns in human readable format the era specifications meaning it will return:
    - the current epoch
    - the current date
    - genesis date
    - epoch intervals
    - epoch interval seconds
    """
    dct_result = {
      'current_epoch' : self.get_current_epoch(),
      'current_date' : self.date_to_str(self.get_current_date()),
      'genesis_date' : self.__genesis_date_str,
      'epoch_intervals' : self.__epoch_intervals,
      'epoch_interval_seconds' :  self.__epoch_interval_seconds,
      'epoch_length' : self.epoch_length,
    }
    return dct_result


  def get_oracle_state(
    self, display=False, 
    start_epoch=None, end_epoch=None,
    as_int=False,
  ):
    """
    Returns the server/oracle state.
    """
    dct_result = self.get_era_specs()
    if start_epoch is None:
      start_epoch = max(1, self.get_current_epoch() - 10)
    certainty = self.get_self_supervisor_capacity(
      as_float=True, start_epoch=start_epoch, end_epoch=end_epoch,
    )
    epochs = sorted(list(certainty.keys()))
    certainty_int = {
      x : int(certainty[x] >= ct.SUPERVISOR_MIN_AVAIL_PRC) for x in epochs
    }
    if as_int:
      certainty = certainty_int
    dct_result['manager'] = {
      'ver' : f"{NODE_VERSION} / {CORE_VERSION} / {SDK_VERSION}",
      'certainty' : certainty, 
    }
    dct_result['manager']['valid'] = sum(certainty_int.values()) == len(certainty)
    dct_result['manager']['supervisor_min_avail_prc'] = ct.SUPERVISOR_MIN_AVAIL_PRC
    if self.get_current_epoch() < 20:
      # at the beginning we dump the epochs
      dct_result['manager']['epochs'] = self.get_node_epochs(self.owner.node_addr)
    for extra_key in _FULL_DATA_INFO_KEYS:
      dct_result['manager'][extra_key.lower()] = self.__full_data.get(extra_key, 'N/A')
    if display:
      self.P("Oracle state:\n{}".format(json.dumps(dct_result, indent=2)))
      self.__last_state_log = time()
    return dct_result


  
  def get_stats(self, display=False, online_only=False, force_refresh=False):
    """
    Returns the overall statistics for all nodes.
    
    Parameters
    ----------
    display : bool
      If True, the statistics are displayed in the console.
      
    online_only : bool
      If True, only the online nodes are considered in the statistics.
      
    Returns
    -------
    dict
      The statistics dictionary.
    """
    stats = self._maybe_calculate_stats( # this always calculates for ALL the nodes including offline ones
      force_refresh=force_refresh
    )
    if online_only:
      # filter the stats for online nodes only
      stats = {
        k: v for k, v in stats.items() if 
          (isinstance(v, dict) and v.get('is_online') in [True, None]) or # if dict and is_online key is True or None (non-node key)
          not isinstance(v, dict) # if not dict, then it is a non-node key
      } # add either online or non-node keys
    if display:
      self.P("Overall statistics:\n{}".format(json.dumps(stats, indent=2)))
    return deepcopy(stats)  # Keep mutable legacy callers outside the published generation.
  
  
  def get_stats_light(self, display=False, online_only=False):
    """
    Return a lightweight statistics payload to avoid expensive per-node lookups.

    Parameters
    ----------
    display : bool
      If True, display the statistics.
    online_only : bool
      If True, include only online nodes.

    Returns
    -------
    dict
      Lightweight statistics payload.
    """
    stats = self.__get_stats(display=False, online_only=online_only, light=True)
    if display:
      self.P("Overall light statistics:\n{}".format(json.dumps(stats, indent=2)))
    return stats


  def get_cached_stats(self, node_addrs=None, online_only=False):
    """Read one completed statistics generation without acquiring the rebuild lock.

    NetMon publishes a new generation after each successful rebuild. Metadata
    readers can select the nodes they need and mutate their returned copy.

    Parameters
    ----------
    node_addrs : iterable of str, optional
      Internal addresses to select. Omission returns all rows.
    online_only : bool, optional
      Apply the same online filter as `get_stats`.

    Returns
    -------
    dict
      Detached rows plus the existing error field. On cold start the error
      explains that the first successful statistics snapshot is still pending.

    Examples
    --------
    >>> rows = manager.get_cached_stats(node_addrs=[addr])
    """
    # Capture both halves together, even when a publisher advances during this read.
    stats, completed = self.__stats_snapshot
    now = time()
    age = now - (completed if completed is not None else self.__stats_started)
    if age > 3 * STATS_CACHE_REFRESH_SECONDS and now - self.__last_stats_warning >= STATS_CACHE_REFRESH_SECONDS:
      self.__last_stats_warning = now  # Limit stale diagnostics across frequent reward requests.
      self.P(f"Network statistics refresh delayed for {age:.0f}s (last success: {completed}).", color='y')
    if stats is None:
      return {'error': 'Network statistics are awaiting their first successful refresh.'}
    if node_addrs is not None:
      # A sixteen-license request only copies the corresponding rows.
      stats = {key: stats[key] for key in node_addrs if key in stats}
    if online_only:
      stats = {k: v for k, v in stats.items() if not isinstance(v, dict) or v.get('is_online') in (True, None)}
    return deepcopy(stats)  # Nested tags and resources must not alias a later reader's response.

  def _maybe_calculate_stats(self, force_refresh=False):
    """Refresh the statistics snapshot once per interval, retaining the last success.

    Concurrent refreshers recheck the interval inside the writer lock.

    Parameters
    ----------
    force_refresh : bool, optional
      Recalculate even if another caller just completed a refresh.

    Returns
    -------
    dict
      Latest successful generation, or an error when no generation is available.

    Examples
    --------
    >>> stats = manager._maybe_calculate_stats()
    """
    def due():
      # A failed build should retry on the next normal interval, including at cold start.
      return force_refresh or self.__last_stats_attempt is None or time() - self.__last_stats_attempt >= STATS_CACHE_REFRESH_SECONDS

    if due():
      with self.log.managed_lock_resource(NETWORK_STATS_MUTEX):
        if due():  # Another caller may have completed the build while we waited.
          self.P("Calculating overall statistics for all nodes ...")
          try:
            stats = self.__get_stats(display=False, online_only=False, light=False)
            if stats.get('error') is not None:
              raise ValueError(stats['error'])  # A failed scan may already contain some node rows.
            detached = deepcopy(stats)  # Detach live lists such as the Oracle state save history.
            self.__stats_snapshot = (detached, time())  # Publish rows and success timestamp together.
            self.P("Overall statistics calculated.")
          except Exception as exc:
            self.P(f"Network statistics refresh failed: {exc}", color='y')
            if self.__stats_snapshot[0] is None:
              return {'error': str(exc)}  # Discard any partially built rows.
          finally:
            self.__last_stats_attempt = time()  # Failed attempts affect retry cadence only.
    stats = self.__stats_snapshot[0]
    return stats if stats is not None else {'error': 'Network statistics are awaiting their first successful refresh.'}


  def __get_stats(self, display=False, online_only=False, light=False):
    """
    Return overall statistics for all nodes.

    Parameters
    ----------
    display : bool
      If True, display the statistics.
    online_only : bool
      If True, include only online nodes.
    light : bool
      If True, skip expensive per-node fields.

    Returns
    -------
    dict
      Statistics payload.
    """
    stats = {'error' : None}
    best_avail = 0
    NR_HIST = 10
    nr_eps = 0   
    try:
      saves = self.__full_data.get(SYNC_SAVES_TS, 'N/A')
      saves_epoch = self.__full_data.get(SYNC_SAVES_EP, 'N/A')
      restarts = self.__full_data.get(SYNC_RESTARTS, 'N/A')
      current_epoch = self.get_current_epoch()
      start_epoch = max(1, current_epoch - NR_HIST)
      certainty = self.get_self_supervisor_capacity(as_float=True, start_epoch=start_epoch)
      oracle_state = None if light else self.get_oracle_state()
      observed_at = self.get_current_date()  # One clock reading belongs to the whole generation.
      for node_addr in list(self.__data):  # Node registration may run during this build.
        try:
          is_online = self.owner.network_node_is_online(
            node_addr, dt_now=observed_at
          )
          node_version = self.owner.network_node_version(node_addr)
          if online_only and not is_online:
              continue
          dt_netmon_last_seen = self.owner.network_node_last_seen(
            node_addr, 
            dt_now=observed_at,
            as_sec=False
          )
          last_seen_ago = self.owner.network_node_last_seen(
            node_addr, 
            dt_now=observed_at,
            as_sec=True
          )
          # Isolate all node metadata access, including identity and displayed liveness.
          netmon_last_seen = self.date_to_str(dt_netmon_last_seen) if dt_netmon_last_seen is not None else 'N/A'
          last_seen_text = self.log.elapsed_to_str(last_seen_ago)
          node_name = self.get_node_name(node_addr)
          if not isinstance(node_name, str) or not node_name.strip():
            node_name = node_addr  # Oracle alias filters require text for every included metadata row.
          eth_addr = self.owner.node_address_to_eth_address(node_addr)
          if light:
            stats[node_addr] = {
              'eth_addr' : eth_addr,
              'alias' : node_name,
              'ver' : node_version,
              'last_state' : netmon_last_seen,
              'last_seen_ago' : last_seen_text,
              'is_online' : is_online,
            }
            continue
          
          mem_total = self.owner.network_node_total_mem(node_addr)
          mem_avail = self.owner.network_node_avail_mem(node_addr)
          cpu_cores = self.owner.network_node_total_cpu_cores(node_addr)
          cpu_cores_avail = self.owner.network_node_avail_cpu_cores(node_addr)
          disk_total = self.owner.network_node_total_disk(node_addr)
          disk_avail = self.owner.network_node_avail_disk(node_addr)
          
          # GPU
          gpu_name = self.owner.network_node_default_gpu_name(node_addr)
          gpu_mem_total = self.owner.network_node_default_gpu_total_mem(node_addr)
          gpu_mem_avail = self.owner.network_node_default_gpu_avail_mem(node_addr)
          gpu_usage = self.owner.network_node_default_gpu_usage(node_addr)
          default_cuda = self.owner.network_node_default_cuda(node_addr, as_int=False)
          debug_data = {}

          tags = self.owner.get_network_node_tags(node_addr)
          # DEBUG:
          if True:
            gpu_status = self.owner.network_node_last_gpu_status(node_addr)
            gpu_info = self.owner.network_node_gpu_summary(node_addr)
            debug_device_id = self.owner.network_node_default_cuda(node_addr, as_int=True)

            debug_data = {
              'gpu_status' : gpu_status,
              'gpu_info' : gpu_info,
              'debug_device_id' : debug_device_id,
            }
          # end DEBUG
        except Exception as exc:
          # Only reads of this node's metadata are isolated. Epoch and refresh invariants still fail the generation.
          now = monotonic()
          if not light and now >= self.__next_row_warning:
            self.__next_row_warning = now + 60
            self.P(f"Unavailable statistics metadata for {node_addr} ({type(exc).__name__})", color='y')
          continue

        dct_epochs = self.get_node_epochs(node_addr, as_list=False, autocomplete=True) or defaultdict(int)
        
        # current epoch hb data
        node_current_epoch_nr_hb = None
        node_current_epoch_1st_hb = None
        node_current_epoch_last_hb = None
        node_current_epoch_id = None
        try: 
          node_current_epoch_data = self.__data[node_addr][EPCT.CURRENT_EPOCH]
          node_current_epoch_id = node_current_epoch_data[EPCT.ID]
          node_current_epoch_hb_timestamps = node_current_epoch_data[EPCT.HB_TIMESTAMPS]
          node_current_epoch_1st_hb = min(node_current_epoch_hb_timestamps) if len(node_current_epoch_hb_timestamps) > 0 else None
          node_current_epoch_last_hb = max(node_current_epoch_hb_timestamps) if len(node_current_epoch_hb_timestamps) > 0 else None
          node_current_epoch_nr_hb = len(node_current_epoch_hb_timestamps)
        except:
          pass
        
        
        # process the previous epoch hb data
        node_last_epoch_data = self.__data[node_addr][EPCT.LAST_EPOCH]
        node_last_epoch_id = node_last_epoch_data[EPCT.ID]
        node_last_epoch_hb_timestamps = node_last_epoch_data[EPCT.HB_TIMESTAMPS]
        node_last_epoch_1st_hb = min(node_last_epoch_hb_timestamps) if len(node_last_epoch_hb_timestamps) > 0 else None
        node_last_epoch_1st_hb = self.date_to_str(node_last_epoch_1st_hb)
        node_last_epoch_last_hb = max(node_last_epoch_hb_timestamps) if len(node_last_epoch_hb_timestamps) > 0 else None
        node_last_epoch_last_hb = self.date_to_str(node_last_epoch_last_hb)
        node_last_epoch_nr_hb = len(node_last_epoch_hb_timestamps)

        node_last_epoch_avail = self.get_node_previous_epoch(node_addr)
        if node_last_epoch_id in self.__data[node_addr][EPCT.LOCAL_EPOCHS]:
          node_last_epoch_avail_local = round(
            self.__data[node_addr][EPCT.LOCAL_EPOCHS][node_last_epoch_id] / EPOCH_MAX_VALUE, 4
          )
        else:
          node_last_epoch_hb_timestamps = sorted(node_last_epoch_hb_timestamps)
          node_last_epoch_avail_local = round(
            self.__calculate_avail_seconds(node_last_epoch_hb_timestamps) / self.epoch_length, 4
          )
        # endif last epoch is in the local cache
        
        epochs_ids = sorted(list(dct_epochs.keys()))
        epochs = [dct_epochs[x] for x in epochs_ids]
        selection = epochs_ids[-NR_HIST:]
        str_last_epochs = str({x : dct_epochs.get(x, 0) for x in selection})
        str_certainty =  ", ".join([
          f"{x}={'Y' if certainty.get(x, 0) >= ct.SUPERVISOR_MIN_AVAIL_PRC else 'N'}" 
          for x in selection
        ])    
        MAX_AVAIL = EPOCH_MAX_VALUE * len(epochs) # max avail possible for this node
        score = sum(epochs)      
        avail = round(score / (MAX_AVAIL + 1e7), 4)
        best_avail = max(best_avail, avail)
        non_zero = len([x for x in epochs if x > 0])
        # Epoch 0 can exist on genesys nodes in case the epoch counting started at 0
        # instead of 1.
        # It is harmful, but can cause log spamming
        nr_eps = len(epochs) - (0 in dct_epochs)
        prev_epoch = self.get_time_epoch() - 1
        first_seen = self.__data[node_addr][EPCT.FIRST_SEEN]
        last_seen = self.__data[node_addr][EPCT.LAST_SEEN]
        if nr_eps != prev_epoch:
          msg = "Epochs mismatch for node: {} - total {} vs prev {}".format(
            node_addr, nr_eps, prev_epoch
          )
          msg += "\nEpochs: {}".format(dct_epochs)
          msg += "\nCurrent epoch: {}".format(current_epoch)
          msg += "\nPrevious epoch: {}".format(self.get_time_epoch() - 1)
          self.P(msg, color='r')
          if abs(nr_eps - prev_epoch) > 1:
            raise ValueError(msg)
        stats[node_addr] = {
          'eth_addr' : eth_addr,
          'alias' : node_name,
          'ver' : node_version,
          'last_state' : netmon_last_seen,
          'last_seen_ago' : last_seen_text,
          'is_online' : is_online,
          'non_zero' : non_zero,
          'overall_availability' : avail,
          'score' : score,
          'first_check' : first_seen,
          'last_check' : last_seen,
          'tags' : tags,
          
          'resources' : {
            'mem_total' : mem_total,
            'mem_avail' : mem_avail,
            'cpu_cores' : cpu_cores,
            'cpu_cores_avail' : cpu_cores_avail,
            'disk_total' : disk_total,
            'disk_avail' : disk_avail,
            'default_cuda' : default_cuda,
            'gpu_name' : gpu_name,
            'gpu_mem_total' : gpu_mem_total,
            'gpu_mem_avail' : gpu_mem_avail,
            'gpu_usage' : gpu_usage,
            'debug_data': debug_data,
          },
          
          'current_epoch' : {
            'id' : node_current_epoch_id,
            'nr_hb' : node_current_epoch_nr_hb,
            '1st_hb' : str(node_current_epoch_1st_hb),
            'last_hb' : str(node_current_epoch_last_hb),
          },
                  
          'recent_history' : {
            'last_10_ep' : str_last_epochs,
            'certainty' : str_certainty,
            'last_epoch_id' : node_last_epoch_id,
            'last_epoch_nr_hb' : node_last_epoch_nr_hb,
            'last_epoch_1st_hb' : node_last_epoch_1st_hb,
            'last_epoch_last_hb' : node_last_epoch_last_hb,
            'last_epoch_avail_local' : node_last_epoch_avail_local,
            'last_epoch_avail' : node_last_epoch_avail,
          }
        }
        if node_addr == self.owner.node_addr and oracle_state is not None:
          stats[node_addr]['oracle'] = oracle_state
        #endif node is current node
      #endfor each node
      if display:
        str_stats = json.dumps(stats, indent=2)
        self.P("EpochManager report at ep {} (max_score: {}, nr_eps: {}):\nRecent saves: {}\nRecent saves epochs: {}\nRecent restars: {}\nOracle info:\n{}\n\nStatuses:\n{}".format(
          current_epoch, best_avail, nr_eps,
          saves, saves_epoch, restarts, 
          json.dumps(oracle_state, indent=2),
          str_stats
        ))
    except Exception as e:
      msg = "Error getting EpochManager stats: {}".format(str(e))
      stats['error'] = msg
    return stats

  def __mark_cached_data_dirty(self, node_addr):
    """
    Mark one node as needing a compact cache refresh.

    Parameters
    ----------
    node_addr : str
      Node address whose cache-relevant epoch history changed.
    """
    if node_addr is not None:
      self._cached_data_dirty_nodes.add(node_addr)
    return

  def __snapshot_cached_node_state(self, node_addr):
    """
    Build the compact cached view for one node.

    Parameters
    ----------
    node_addr : str
      Node address.

    Returns
    -------
    dict or None
      Compact node cache containing only the epoch history needed by the
      cache-backed read paths.
    """
    node_data = self.__data.get(node_addr)
    if node_data is None:
      return None
    return {
      EPCT.NAME: node_data.get(EPCT.NAME),
      EPCT.EPOCHS: dict(node_data.get(EPCT.EPOCHS, {})),
    }

  def __get_epochmon_lock_for_cache_refresh(self, force=False):
    """
    Try to acquire the epoch mutex without heavily contending with heartbeats.

    Parameters
    ----------
    force : bool, optional
      When True, allow a very short bounded wait before giving up.

    Returns
    -------
    object or None
      A lock object that must be released by the caller, the string
      ``"managed"`` when only the blocking managed-lock API is available, or
      ``None`` when the best-effort acquire should be skipped.

    Notes
    -----
    When the logger exposes its internal lock table, this helper reuses the
    same per-resource lock object as :meth:`self.log.managed_lock_resource` so
    best-effort cache refresh contends with the normal epoch mutex. New lock
    entries are created under the logger's table mutex to avoid racing the
    standard logger lock-creation path.
    """
    lock_table = getattr(self.log, "_lock_table", None)
    if lock_table is None:
      return "managed"
    lock_table_mutex = getattr(self.log, "_lock_table_mutex", None)
    if lock_table_mutex is not None:
      lock_table_mutex.acquire(blocking=True)
    try:
      lock = lock_table.get(EPOCHMON_MUTEX)
      if lock is None:
        lock = Lock()
        lock_table[EPOCHMON_MUTEX] = lock
    finally:
      if lock_table_mutex is not None:
        lock_table_mutex.release()
    acquired = lock.acquire(timeout=0.01) if force else lock.acquire(blocking=False)
    if not acquired:
      return None
    return lock

  def _snapshot_data_for_cache_refresh(self, force=False, with_lock=True):
    """
    Snapshot the compact cached epoch view for dirty nodes.

    Parameters
    ----------
    force : bool, optional
      When True, prefer refreshing now, but still fail open if the epoch mutex
      is contended for longer than the bounded acquire interval.
    with_lock : bool, optional
      When False, assume the caller already holds ``EPOCHMON_MUTEX``.

    Returns
    -------
    tuple[dict, int] or None
      The compact cache entries keyed by node address together with the number
      of dirty nodes consumed by the refresh, or None when the refresh was
      skipped due to lock contention.
    """
    def _build_snapshot_locked():
      dirty_nodes = set(self._cached_data_dirty_nodes)
      if force and (not dirty_nodes or len(self.cached_data) == 0):
        dirty_nodes.update(self.__data.keys())
      if len(dirty_nodes) == 0:
        return {}, 0
      snapshot = {}
      for node_addr in dirty_nodes:
        node_snapshot = self.__snapshot_cached_node_state(node_addr)
        if node_snapshot is not None:
          snapshot[node_addr] = node_snapshot
      self._cached_data_dirty_nodes.difference_update(dirty_nodes)
      return snapshot, len(dirty_nodes)

    if not with_lock:
      return _build_snapshot_locked()

    epoch_lock = self.__get_epochmon_lock_for_cache_refresh(force=force)
    if epoch_lock is None:
      return None
    if epoch_lock == "managed":
      with self.log.managed_lock_resource(EPOCHMON_MUTEX):
        return _build_snapshot_locked()
    try:
      return _build_snapshot_locked()
    finally:
      epoch_lock.release()

  def maybe_update_cached_data(self, force=False, with_lock=True):
    """
    Refresh the compact cached epoch view used by read-heavy helpers.

    Parameters
    ----------
    force : bool, optional
      When True, request a prompt refresh while still preferring heartbeat
      ingestion over waiting on ``EPOCHMON_MUTEX``.
    with_lock : bool, optional
      When False, assume the caller already holds ``EPOCHMON_MUTEX``.

    Notes
    -----
    This refresh is best-effort. If the helper cannot acquire the epoch mutex
    within the allowed policy for the current call, the refresh is skipped and
    the previous cache remains in place. Existing logs report whether the
    refresh updated the cache or was skipped due to mutex contention.

    Returns
    -------
    None
    """
    if force or self._last_cached_data_refresh is None or time() - self._last_cached_data_refresh > CACHE_DATA_REFRESH_SECONDS:
      self.P(f"Updating epoch manager cached data (force={force})...")
      refresh_start = time()
      lock_start = time()
      try:
        result = self._snapshot_data_for_cache_refresh(force=force, with_lock=with_lock)
      except Exception as e:
        self.P(f"Error updating cached data: {str(e)}", color='r')
        return
      lock_elapsed = time() - lock_start
      if result is None:
        self.P(
          "Epoch manager cached data refresh skipped (force={}, epochmon_mutex_busy=True)".format(force)
        )
        return
      snapshot, dirty_nodes = result
      if len(snapshot) > 0:
        refreshed_cache = dict(self.cached_data)
        refreshed_cache.update(snapshot)
        self.cached_data = refreshed_cache
      elif force and len(self.cached_data) == 0:
        self.cached_data = {}
      self._last_cached_data_refresh = time()
      elapsed = time() - refresh_start
      self.P(
        "Epoch manager cached data updated (elapsed={:.4f}s, epochmon_mutex={:.4f}s, dirty_nodes={})".format(
          elapsed, lock_elapsed, dirty_nodes
        )
      )
    return

### Below area contains the methods for availability resulted from multi-oracle sync

  def get_last_sync_epoch(self):
    """
    Returns the last sync epoch.

    Returns
    -------
    int
      The last sync epoch.
    """
    return self.__full_data.get(SYNC_LAST_EPOCH, INITIAL_SYNC_EPOCH)


  def get_epoch_availability(self, epoch, return_additional=False):
    """
    Returns the availability table for a given epoch.

    Parameters
    ----------
    epoch : int
      The epoch id.

    return_additional: bool
      Whether to return the signatures and CID alongside the availability table or not

    Returns
    -------
    (availability_table, signatures, agreement_cid, signatures_cid) if return_additional else availability_table, where
    availability_table: dict
      The availability table for the specified epoch.
    signatures: dict
      The signatures recorded for the current epoch.
    agreement_cid: str
      The CID of the agreement for the current epoch if it was
      stored in R1FS. None otherwise.
    signatures_cid: str
      The CID of the signatures for the current epoch if it was
      stored in R1FS. None otherwise.
    """

    availability_table = {}
    epoch_signatures = {}
    epoch_agreement_cid = self.__full_data[SYNC_AGREEMENT_CID].get(epoch, None)
    epoch_signatures_cid = self.__full_data[SYNC_SIGNATURES_CID].get(epoch, None)

    if self.is_epoch_valid(epoch):
      for node_addr in self.__data:
        availability_table[node_addr] = self.get_node_epoch(node_addr=node_addr, epoch_id=epoch)
      # end for each node
      # self.__data[EPCT.SIGNATURES] is a defaultdict(dict), thus there is no need for .get() here
      epoch_signatures = self.__full_data[SYNC_SIGNATURES][epoch]
    # endif epoch is valid

    return (
      availability_table, epoch_signatures, epoch_agreement_cid, epoch_signatures_cid
    ) if return_additional else availability_table


  def get_faulty_epochs(self):
    """
    Get all passed epochs for which the consensus could not be achieved.
    Returns
    -------
    list : all passed epochs for which the consensus could not be achieved.
    """
    return self.__full_data[FAULTY_EPOCHS]


  def is_epoch_faulty(self, epoch):
    """
    Checks if an epoch is marked as faulty.

    Parameters
    ----------
    epoch : int
      The epoch id.

    Returns
    -------
    bool
      True if the epoch is marked as faulty, False otherwise.
    """
    return epoch in self.__full_data[FAULTY_EPOCHS]


  def is_epoch_valid(self, epoch):
    """
    Checks if an epoch is valid(consensus was achieved).

    Parameters
    ----------
    epoch : int
      The epoch id.

    Returns
    -------
    bool
      True if the epoch is valid, False otherwise.
    """
    return not self.is_epoch_faulty(epoch)


  def mark_epoch_as_faulty(self, epoch, debug=True):
    """
    Marks an epoch as faulty. This means that consensus was not achieved for the given epoch.
    In this case all nodes with licenses associated prior to it will be considered as fully available.
    Parameters
    ----------
    epoch : int
      The epoch id.
    debug : bool
      If True, the debug messages are displayed.

    Returns
    -------
    bool
      True if the epoch was successfully marked as faulty, False otherwise.
    """
    success = True
    last_sync_epoch = self.get_last_sync_epoch()

    if epoch <= last_sync_epoch:
      if debug:
        self.P(f"Epoch {epoch} is not greater than last sync epoch {last_sync_epoch}. Skipping marking.", color='r')
      success = False
      return success

    if epoch in self.__full_data[FAULTY_EPOCHS]:
      if debug:
        self.P(f"Epoch {epoch} is already marked as faulty. Skipping marking.", color='r')
      success = False
      return success

    self.__full_data[FAULTY_EPOCHS].append(epoch)
    if debug:
      self.P(f"Epoch {epoch} marked as faulty.")
    return success


  def unmark_epoch_as_faulty(self, epoch, debug=True):
    """
    Unmarks an epoch as faulty. This means that consensus was achieved for the given epoch.
    This can happen if the epoch is marked as faulty, but later it's requested again and
    a valid consensus was, in fact, reached.
    Will be used only in `update_epoch_availability` method.

    Parameters
    ----------
    epoch : int
      The epoch id.

    Returns
    -------
    bool
      True if the epoch was successfully unmarked as faulty, False otherwise.
    """
    success = True
    # TODO: maybe check if the epoch is lower than the last synced one.
    #  Should not be necessary since it's called only from `update_epoch_availability`
    #  after validating the signatures from oracles.

    if epoch not in self.__full_data[FAULTY_EPOCHS]:
      if debug:
        self.P(f"Epoch {epoch} is not marked as faulty. Skipping unmarking.", color='r')
      success = False
      return success

    self.__full_data[FAULTY_EPOCHS].remove(epoch)
    if debug:
      self.P(f"Epoch {epoch} unmarked as faulty.")
    return success


  def add_cid_for_epoch(
      self, epoch, agreement_cid,
      signatures_cid,
      debug=False
  ):
    """
    Adds the agreement CID for the given epoch.

    Parameters
    ----------
    epoch : int
      The epoch id.

    agreement_cid : str
      The agreement CID.

    signatures_cid : str
      The signatures CID.

    Returns
    -------
    bool
      True if the agreement CID was added successfully, False otherwise.
    """
    signatures = self.__full_data[SYNC_SIGNATURES].get(epoch) or {}
    if len(signatures) == 0:
      if debug:
        self.P(f"No signatures found for epoch {epoch}. Skipping CID addition.", color='r')
      return False
    self.__full_data[SYNC_AGREEMENT_CID][epoch] = agreement_cid
    self.__full_data[SYNC_SIGNATURES_CID][epoch] = signatures_cid
    self.__mark_signature_snapshot_dirty(epoch)
    if debug:
      self.P(f"Agreement CID and signatures CID for epoch {epoch} added successfully.")
    return True


  def update_epoch_availability(
      self, epoch: int, availability_table: dict,
      agreement_signatures: dict, agreement_cid: str,
      signatures_cid: str = None,
      debug: bool = False
  ):
    """
    Updates the epoch availability for a given epoch.

    !! IMPORTANT !!
    ---------------
    Make sure the epoch is strictly greater than the last sync epoch.
    It is ideal that this method is called with `epoch == last_sync_epoch + 1`.

    Parameters
    ----------
    epoch : int
      The epoch id.

    availability_table : dict
      The availability table.

    agreement_signatures : dict
      The agreement signatures.

    agreement_cid : str
      The agreement CID in case the agreement was stored in R1FS.

    signatures_cid : str
      The signatures CID in case the signatures were stored in R1FS.

    debug : bool
      If True, the debug messages are displayed.
    """
    success = True
    last_sync_epoch = self.get_last_sync_epoch()

    # assert epoch > last_sync_epoch, \
    #   f"Epoch {epoch} is not greater than last sync epoch {last_sync_epoch}"
    if epoch <= last_sync_epoch:
      self.P(f"Epoch {epoch} is not greater than last sync epoch {last_sync_epoch}. Skipping update.", color='r')
      success = False
      return success

    for node_addr in availability_table:
      if node_addr not in self.__data:
        self.__initialize_new_node(node_addr)
      if debug:
        self.P(f'DEBUG self.__data before update: {self.__data[node_addr]}')
      self.__data[node_addr][EPCT.EPOCHS][epoch] = availability_table[node_addr]
      self.__mark_cached_data_dirty(node_addr)
      if debug:
        self.P(f'DEBUG self.__data after update: {self.__data[node_addr]}')
    self.__full_data[SYNC_SIGNATURES][epoch] = agreement_signatures
    self.__full_data[SYNC_AGREEMENT_CID][epoch] = agreement_cid
    self.__full_data[SYNC_SIGNATURES_CID][epoch] = signatures_cid
    self.__mark_signature_snapshot_dirty(epoch)
    self.__full_data[SYNC_LAST_EPOCH] = epoch

    self.P(f"Epoch {epoch} availability updated successfully.")

    if epoch in self.get_faulty_epochs():
      self.P(f"Epoch {epoch} previously marked as faulty. Maybe unmarking...", color='r')
      success = self.unmark_epoch_as_faulty(epoch)
      if success:
        self.P(f"Epoch {epoch} unmarked as faulty.")
    # endif epoch previously marked as faulty

    return success




if __name__ == '__main__':
  from naeural_core.core_logging import Logger
  from naeural_core.main.net_mon import NetworkMonitor
  
  FN_NETWORK = r"_local_cache\_data\network_monitor\db.pkl"
  
  EPOCH_MANAGER_DEBUG = False
  
  l = Logger('EPOCH', base_folder='.', app_folder='_local_cache')
  
  DATES = [
    '2024-07-08 12:00:00',
    '2024-07-07 12:00:00',
    '2024-07-08 12:00:00',
    '2024-07-09 12:00:00',
    '2024-07-10 12:00:00',
  ]
  
  NODES = [
    '0xai_AkyWQ91tdk0QdJfH70nmRG6euFjxwYf1FSC7mBdtIbTh',
    '0xai_AgNxIxNN6RsDqBa0d5l2ZQpy7y-5bnbP55xej4OvcitO',
  ]
  
  # make sure you have a recent (today) save network status
  # eng1 = EpochsManager(log=l, owner=1234, debug_date=DATES[0], debug=True)
  # eng2 = EpochsManager(log=l, owner=None, debug_date=DATES[1])
  # assert id(eng1) == id(eng2)
  
  PREDEFINED_TESTS = {
    'aid_01' : {
      'date' :'2025-01-24 09:07:00',
      'addr' : '0xai_AleLPKqUHV-iPc-76-rUvDkRWW4dFMIGKW1xFVcy65nH'
    },
    'nen-2' : {
      'date' :'2025-01-24 11:26:00',
      'addr' : '0xai_Amfnbt3N-qg2-qGtywZIPQBTVlAnoADVRmSAsdDhlQ-6'      
    }
  }
  
  CHOSEN_TEST = 'nen-2'
  
  CURRENT_DATE = PREDEFINED_TESTS[CHOSEN_TEST]['date']
  NODE_ADDR = PREDEFINED_TESTS[CHOSEN_TEST]['addr']
  
  if True:
    netmon = NetworkMonitor(
      log=l, node_name=CHOSEN_TEST, node_addr=NODE_ADDR,
      # epoch_manager=eng
    )
  else:
    netmon = NetworkMonitor(
      log=l, node_name='aid_hpc', node_addr='0xai_AgNxIxNN6RsDqBa0d5l2ZQpy7y-5bnbP55xej4OvcitO'
    )
    
  # eng.owner = netmon
  eng = netmon.epoch_manager
  
  
  TEST_A = False
  TEST_B = True
  
  if TEST_A:
    assert id(eng) == id(netmon.epoch_manager)  

    has_data = netmon.network_load_status(FN_NETWORK)
    
    if has_data:    
      l.P("Current time epoch is: {} ({})".format(eng.get_time_epoch(), eng.epoch_to_date()))
      
      nodes = netmon.all_nodes
          
      dct_hb = {}
      
      # now check the nodes for some usable data
      _current_epoch = eng.get_time_epoch()
      for node_addr in nodes:
        hbs = netmon.get_box_heartbeats(node_addr)
        idx = -1
        done = False
        good_hbs = defaultdict(list)
        for hb in hbs:
          ep = eng.get_epoch_id(hb[ct.PAYLOAD_DATA.EE_TIMESTAMP])
          if ep >= _current_epoch:
            good_hbs[ep].append(hb)
        if len(good_hbs) > 0:
          dct_hb[node_addr] = good_hbs
      
      l.P("Data available for epochs:\n{}".format(
        "\n".join(["{}: {}".format(x, list(dct_hb[x].keys())) for x in dct_hb]) 
      ))
      
      
      for step in range(5):
        current_date = DATES[step]
        eng._set_dbg_date(current_date)
        epoch = eng.get_epoch_id(current_date)
        l.P("Running step {} - epoch {} / {}".format(
          step, epoch, current_date), color='b'
        )
        epoch_has_data = any([epoch in dct_hb[x] for x in dct_hb])
        if epoch_has_data:
          l.P("Starting registering data for epoch {}...".format(eng.get_current_epoch()), color='b')
        data_counter = 0
        for node_addr in dct_hb:
          for hb in dct_hb[node_addr][epoch]:
            eng.register_data(node_addr, hb)
            data_counter += 1
        if data_counter > 0:
          l.P("Data loaded ({}) for epoch {}.".format(
            data_counter, eng.get_current_epoch()), color='g'
          )
        else:
          l.P("No data registered for epoch {}.".format(eng.get_current_epoch()), color='r')
        #endif had data
      #endfor each step
      final_date = DATES[-1]
      l.P("Done all steps, setting final date: {}".format(final_date), color='b')
      eng._set_dbg_date(final_date)    
      eng.maybe_close_epoch()
      
      l.P('{}: {}'.format(
        eng.get_node_name(NODES[-2]), eng.get_node_epochs(NODES[-2], as_list=True))
      )
      l.P('{}: {}'.format(
        eng.get_node_name(NODES[-1]), eng.get_node_epochs(NODES[-1], as_list=True))
      )    
  #endif TEST_A
  
  if TEST_B:
    str_date = CURRENT_DATE
    debug_date = l.str_to_date(str_date) # get date
    debug_date = debug_date.astimezone(timezone.utc) # convert to UTC
    eng._set_dbg_date(debug_date)
    inf = eng.get_stats(display=True, online_only=True)
    m, t, top = l.get_obj_size(obj=netmon.all_heartbeats, top_consumers=20, return_tree=True)
    # l.P("Heartbeats size: {:,.0f} MB".format(m / 1024 / 1024))
    eng.get_current_epoch_availability(NODE_ADDR)
  
