import os
import random
import time
import unittest
from datetime import datetime, timedelta, timezone
from threading import Event, Lock, Thread
from unittest.mock import patch

from naeural_core import constants as ct
from naeural_core.core_logging import Logger
from naeural_core.main.epochs_manager import EPCT, EpochsManager, SYNC_NODES, SYNC_SIGNATURES
from naeural_core.main.net_mon import NetworkMonitor

N_NODES = 100
N_HEARTBEATS = 24 * 60 * 6
STRESS_TEST_ENV = "EE_EPOCHS_STRESS_TEST"
DEFAULT_STRESS_TEST = "1"  # change to "0" in order to disable this by default
DEFAULT_SHOW_TEST_LOGS = "0"  # enable by setting this to "1"


class _DummyLock:
  def __init__(self, lock):
    self._lock = lock

  def __enter__(self):
    self._lock.acquire()
    return self

  def __exit__(self, exc_type, exc, tb):
    self._lock.release()
    return False


class _StubLogger:
  def __init__(self):
    self._lock = Lock()
    self.utc_offset = "UTC+0"

  def P(self, *args, **kwargs):  # pylint: disable=unused-argument
    if os.environ.get("EE_TEST_LOGS", DEFAULT_SHOW_TEST_LOGS) == "1":
      print(*args)
    return

  def start_timer(self, *args, **kwargs):  # pylint: disable=unused-argument
    return

  def stop_timer(self, *args, **kwargs):  # pylint: disable=unused-argument
    return

  def save_pickle_to_data(self, *args, **kwargs):  # pylint: disable=unused-argument
    return

  def load_pickle_from_data(self, *args, **kwargs):  # pylint: disable=unused-argument
    return None

  def get_data_file(self, *args, **kwargs):  # pylint: disable=unused-argument
    return None

  def managed_lock_resource(self, *args, **kwargs):  # pylint: disable=unused-argument
    return _DummyLock(self._lock)

  def str_to_date(self, date_str):
    return datetime.strptime(date_str, "%Y-%m-%d %H:%M:%S")

  def elapsed_to_str(self, seconds):  # pylint: disable=unused-argument
    return str(seconds)


class _StubOwner:
  def __init__(self, node_addr="0xNODE1", node_name="NODE1"):
    self.node_addr = node_addr
    self.node_name = node_name

  def node_address_to_eth_address(self, node_addr):
    return f"eth_{node_addr}"

  def network_node_eeid(self, node_addr):
    return f"EE_{node_addr}"

  def network_node_hb_interval(self, addr=None):  # pylint: disable=unused-argument
    return 10

  def network_node_info_available(self, node_addr):
    return True  # Every fixture node initially has NetMon telemetry.

  def network_node_is_online(self, node_addr, dt_now=None):  # pylint: disable=unused-argument
    return True

  def network_node_version(self, node_addr):  # pylint: disable=unused-argument
    return "0.0.0"

  def network_node_last_seen(self, node_addr, dt_now=None, as_sec=False):  # pylint: disable=unused-argument
    return 0 if as_sec else None

  def network_node_total_mem(self, node_addr):  # pylint: disable=unused-argument
    return 0

  def network_node_avail_mem(self, node_addr):  # pylint: disable=unused-argument
    return 0

  def network_node_total_cpu_cores(self, node_addr):  # pylint: disable=unused-argument
    return 0

  def network_node_avail_cpu_cores(self, node_addr):  # pylint: disable=unused-argument
    return 0

  def network_node_total_disk(self, node_addr):  # pylint: disable=unused-argument
    return 0

  def network_node_avail_disk(self, node_addr):  # pylint: disable=unused-argument
    return 0

  def network_node_default_gpu_name(self, node_addr):  # pylint: disable=unused-argument
    return None

  def network_node_default_gpu_total_mem(self, node_addr):  # pylint: disable=unused-argument
    return None

  def network_node_default_gpu_avail_mem(self, node_addr):  # pylint: disable=unused-argument
    return None

  def network_node_default_gpu_usage(self, node_addr):  # pylint: disable=unused-argument
    return None

  def network_node_default_cuda(self, node_addr, as_int=False):  # pylint: disable=unused-argument
    return -1 if as_int else "N/A"

  def get_network_node_tags(self, node_addr):  # pylint: disable=unused-argument
    return {}

  def network_node_last_gpu_status(self, node_addr):  # pylint: disable=unused-argument
    return None

  def network_node_gpu_summary(self, node_addr):  # pylint: disable=unused-argument
    return {}


class _StubBlockEngine:
  def maybe_remove_prefix(self, addr):
    return addr

  def maybe_remove_addr_prefix(self, addr):
    return addr

  def _add_prefix(self, addr):
    return addr

  def node_address_to_eth_address(self, addr):
    return f"eth_{addr}"


class _StubEpochManager:
  def __init__(self):
    self.calls = []

  def register_data(self, addr, data):
    self.calls.append((addr, dict(data)))
    return


class TestEpochsManager(unittest.TestCase):
  def setUp(self):
    if hasattr(EpochsManager, "_instance"):
      delattr(EpochsManager, "_instance")
    self._env_backup = {}
    for key in (ct.BASE_CT.EE_EPOCH_INTERVALS_KEY, ct.BASE_CT.EE_EPOCH_INTERVAL_SECONDS_KEY):
      if key in os.environ:
        self._env_backup[key] = os.environ[key]
      else:
        self._env_backup[key] = None
    os.environ[ct.BASE_CT.EE_EPOCH_INTERVALS_KEY] = "48"
    os.environ[ct.BASE_CT.EE_EPOCH_INTERVAL_SECONDS_KEY] = "3600"
    self._build_manager()

  def _build_manager(self, current_epoch=0, debug=False):
    """
    Build a fresh manager at the requested synthetic epoch.

    Parameters
    ----------
    current_epoch : int, optional
      Epoch in which the synthetic wall clock should start.
    debug : bool, optional
      Whether to enable verbose epoch recalculation results.
    """
    if hasattr(EpochsManager, "_instance"):
      delattr(EpochsManager, "_instance")
    self.log = _StubLogger()
    self.owner = _StubOwner()
    genesis = datetime.strptime(ct.DEFAULT_GENESYS_EPOCH_DATE, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    debug_date = genesis + timedelta(seconds=(current_epoch * self._configured_epoch_length) + 1)
    self.manager = EpochsManager(log=self.log, owner=self.owner, debug=debug, debug_date=debug_date)
    self.manager._EpochsManager__initialize_new_node(self.owner.node_addr)
    self.manager.maybe_close_epoch()
    return self.manager

  @property
  def _configured_epoch_length(self):
    return (
      int(os.environ[ct.BASE_CT.EE_EPOCH_INTERVALS_KEY]) *
      int(os.environ[ct.BASE_CT.EE_EPOCH_INTERVAL_SECONDS_KEY])
    )

  def tearDown(self):
    if hasattr(EpochsManager, "_instance"):
      delattr(EpochsManager, "_instance")
    for key, value in self._env_backup.items():
      if value is None:
        os.environ.pop(key, None)
      else:
        os.environ[key] = value

  def _make_hb(self, ts):
    """
    Build a heartbeat payload for a given timestamp.

    Parameters
    ----------
    ts : datetime
      Timestamp for the heartbeat.

    Returns
    -------
    dict
      Heartbeat payload.
    """
    return {
      ct.PAYLOAD_DATA.EE_TIMESTAMP: ts.strftime(ct.HB.TIMESTAMP_FORMAT),
      ct.PAYLOAD_DATA.EE_TIMEZONE: "UTC+0",
    }
  
  def _generate_hb_data(
    self, n_nodes, n_heartbeats,
    start=None, step_seconds=10,
    jitter_seconds=0, gap_every=0,
    out_of_order_prob=0.0, seed=42,
  ):
    """
    Generate heartbeat streams for stress testing.

    Parameters
    ----------
    n_nodes : int
      Number of nodes.
    n_heartbeats : int
      Number of heartbeats per node.
    start : datetime or None
      Start timestamp for heartbeats.
    step_seconds : int
      Base step between heartbeats.
    jitter_seconds : int
      Random jitter added to timestamps.
    gap_every : int
      Insert a larger gap after every N heartbeats (0 disables).
    out_of_order_prob : float
      Probability of swapping adjacent heartbeats to simulate out-of-order delivery.
    seed : int
      Random seed for reproducibility.

    Returns
    -------
    dict
      Mapping of node address to list of (node_addr, heartbeat_payload).
    """
    rng = random.Random(seed)
    genesis = self.manager.genesis_date
    start = start or (genesis + timedelta(seconds=1))
    data = {}
    for node_idx in range(n_nodes):
      node_addr = f"0xNODE{node_idx}"
      ts = start
      node_hb = []
      for _ in range(n_heartbeats):
        jitter = rng.randint(-jitter_seconds, jitter_seconds) if jitter_seconds else 0
        node_hb.append((node_addr, self._make_hb(ts + timedelta(seconds=jitter))))
        ts = ts + timedelta(seconds=step_seconds)
        if gap_every and (len(node_hb) % gap_every == 0):
          ts = ts + timedelta(seconds=step_seconds * 6)
      if out_of_order_prob > 0 and len(node_hb) > 1:
        for idx in range(1, len(node_hb)):
          if rng.random() < out_of_order_prob:
            node_hb[idx - 1], node_hb[idx] = node_hb[idx], node_hb[idx - 1]
        if node_idx == 0:
          first_ts_str = node_hb[0][1][ct.PAYLOAD_DATA.EE_TIMESTAMP]
          first_ts = datetime.strptime(first_ts_str, ct.HB.TIMESTAMP_FORMAT)
          node_hb[1] = (node_addr, self._make_hb(first_ts - timedelta(seconds=1)))
      data[node_addr] = node_hb
    return data

  def test_eth_lookup_miss_converts_only_unmapped_nodes(self):
    for node_addr in ("0xNODE2", "0xNODE3"):
      self.manager._EpochsManager__initialize_new_node(node_addr)
    converted = []
    convert = self.owner.node_address_to_eth_address
    self.owner.node_address_to_eth_address = lambda addr: converted.append(addr) or convert(addr)

    self.assertEqual(self.manager.eth_to_internal("eth_0xNODE2"), "0xNODE2")
    for _ in range(3):
      self.assertIsNone(self.manager.eth_to_internal("eth_0xOFFLINE"))
    self.assertEqual(converted, [])

    # A node that reached the data without being mapped is converted once, on the next miss.
    self.manager._EpochsManager__data["0xNODE4"] = {}
    self.assertEqual(self.manager.eth_to_internal("eth_0xNODE4"), "0xNODE4")
    self.assertIsNone(self.manager.eth_to_internal("eth_0xOFFLINE"))
    self.assertEqual(converted, ["0xNODE4"])

  def test_epochs_range_matches_slice(self):
    node_addr = self.owner.node_addr
    for epoch in range(1, 6):
      self.manager.update_epoch_availability(
        epoch=epoch,
        availability_table={node_addr: epoch * 10},
        agreement_signatures={"sig": "x"},
        agreement_cid="cid",
        signatures_cid="scid",
        debug=False,
      )
    self.manager.maybe_update_cached_data(force=True)

    full_epochs = self.manager.get_node_epochs(node_addr, autocomplete=True, as_list=False)
    range_epochs = self.manager.get_node_epochs_range(
      node_addr=node_addr,
      start_epoch=2,
      end_epoch=4,
      as_list=False,
      autocomplete=True,
    )
    expected = {ep: full_epochs.get(ep, 0) for ep in range(2, 5)}
    self.assertEqual(range_epochs, expected)

  def test_accumulator_matches_legacy(self):
    node_addr = self.owner.node_addr
    genesis = self.manager.genesis_date
    start = genesis + timedelta(seconds=1)
    timestamps = [
      start,
      start + timedelta(seconds=10),
      start + timedelta(seconds=20),
      start + timedelta(seconds=60),
      start + timedelta(seconds=70),
    ]
    for ts in timestamps:
      self.manager.register_data(node_addr, self._make_hb(ts))

    legacy_avail = self.manager._EpochsManager__calc_node_avail_seconds(
      node_addr, time_between_heartbeats=10
    )
    accum_avail = self.manager._EpochsManager__get_accumulated_avail_seconds(node_addr)
    self.assertAlmostEqual(legacy_avail, accum_avail, places=4)
    self.manager._EpochsManager__recalculate_current_epoch_for_node(node_addr)
    local_epochs = self.manager._EpochsManager__data[node_addr][EPCT.LOCAL_EPOCHS]
    self.assertIn(self.manager.get_time_epoch(), local_epochs)

  def test_cached_data_refresh_builds_compact_epoch_view(self):
    node_addr = self.owner.node_addr
    self.manager.update_epoch_availability(
      epoch=1,
      availability_table={node_addr: 42},
      agreement_signatures={"sig": "x"},
      agreement_cid="cid",
      signatures_cid="scid",
      debug=False,
    )

    self.manager.maybe_update_cached_data(force=True)

    cached_state = self.manager.get_node_state(node_addr)
    self.assertIsNotNone(cached_state)
    self.assertEqual(set(cached_state.keys()), {EPCT.NAME, EPCT.EPOCHS})
    self.assertEqual(cached_state[EPCT.EPOCHS][1], 42)

  def test_get_full_node_state_preserves_runtime_epoch_fields(self):
    node_addr = self.owner.node_addr
    ts = self.manager.genesis_date + timedelta(seconds=11)
    self.manager.register_data(node_addr, self._make_hb(ts))

    full_state = self.manager.get_full_node_state(node_addr)

    self.assertIsNotNone(full_state)
    self.assertIn(EPCT.CURRENT_EPOCH, full_state)
    self.assertIn(EPCT.LAST_EPOCH, full_state)
    self.assertIn(EPCT.HB_TIMESTAMPS, full_state[EPCT.CURRENT_EPOCH])
    self.assertIsInstance(full_state[EPCT.CURRENT_EPOCH][EPCT.HB_TIMESTAMPS], set)

  def test_cached_data_refresh_updates_only_dirty_nodes(self):
    first_node = self.owner.node_addr
    second_node = "0xNODE2"
    self.manager._EpochsManager__initialize_new_node(second_node)

    self.manager.update_epoch_availability(
      epoch=1,
      availability_table={first_node: 10, second_node: 20},
      agreement_signatures={"sig": "x"},
      agreement_cid="cid",
      signatures_cid="scid",
      debug=False,
    )
    self.manager.maybe_update_cached_data(force=True)

    initial_second_cache = dict(self.manager.get_node_state(second_node)[EPCT.EPOCHS])

    self.manager.update_epoch_availability(
      epoch=2,
      availability_table={first_node: 30},
      agreement_signatures={"sig": "y"},
      agreement_cid="cid2",
      signatures_cid="scid2",
      debug=False,
    )
    self.manager.maybe_update_cached_data(force=True)

    self.assertEqual(self.manager.get_node_state(first_node)[EPCT.EPOCHS][2], 30)
    self.assertEqual(self.manager.get_node_state(second_node)[EPCT.EPOCHS], initial_second_cache)

  def test_cached_data_refresh_skip_on_contention_keeps_previous_cache(self):
    node_addr = self.owner.node_addr
    self.manager.update_epoch_availability(
      epoch=1,
      availability_table={node_addr: 11},
      agreement_signatures={"sig": "x"},
      agreement_cid="cid",
      signatures_cid="scid",
      debug=False,
    )
    self.manager.maybe_update_cached_data(force=True)
    previous_cache = dict(self.manager.cached_data[node_addr][EPCT.EPOCHS])
    previous_refresh = self.manager._last_cached_data_refresh

    epoch_lock = Lock()
    epoch_lock.acquire()
    self.log._lock_table = {"epochmon_mutex": epoch_lock}
    try:
      self.manager.update_epoch_availability(
        epoch=2,
        availability_table={node_addr: 22},
        agreement_signatures={"sig": "y"},
        agreement_cid="cid2",
        signatures_cid="scid2",
        debug=False,
      )
      self.manager.maybe_update_cached_data(force=False)
    finally:
      epoch_lock.release()

    self.assertEqual(self.manager.cached_data[node_addr][EPCT.EPOCHS], previous_cache)
    self.assertEqual(self.manager._last_cached_data_refresh, previous_refresh)

  def test_save_status_preserves_old_signature_epochs_while_refreshing_new_ones(self):
    node_addr = self.owner.node_addr
    saved_payloads = []

    def _capture_pickle(data, **kwargs):
      saved_payloads.append(data)
      return

    self.log.save_pickle_to_data = _capture_pickle

    self.manager.update_epoch_availability(
      epoch=1,
      availability_table={node_addr: 11},
      agreement_signatures={"sig_a": "va"},
      agreement_cid="cid1",
      signatures_cid="scid1",
      debug=False,
    )
    self.manager.save_status()

    self.manager.update_epoch_availability(
      epoch=2,
      availability_table={node_addr: 22},
      agreement_signatures={"sig_b": "vb"},
      agreement_cid="cid2",
      signatures_cid="scid2",
      debug=False,
    )
    self.manager.save_status()

    latest_snapshot = saved_payloads[-1]
    self.assertEqual(latest_snapshot[SYNC_SIGNATURES][1], {"sig_a": "va"})
    self.assertEqual(latest_snapshot[SYNC_SIGNATURES][2], {"sig_b": "vb"})
    self.assertEqual(self.manager._dirty_signature_epochs, set())

  def test_maybe_close_epoch_persists_snapshot_dict_on_epoch_transition(self):
    saved_payloads = []

    def _capture_pickle(data, **kwargs):
      saved_payloads.append(data)
      return

    self.log.save_pickle_to_data = _capture_pickle
    self.manager._set_dbg_date(self.manager.genesis_date + timedelta(seconds=self.manager.epoch_length + 1))

    closed_epoch = self.manager.maybe_close_epoch()

    self.assertEqual(closed_epoch, 0)
    self.assertTrue(len(saved_payloads) > 0)
    self.assertIsInstance(saved_payloads[-1], dict)

  def test_delayed_pre_rollover_save_cannot_replace_new_epoch_on_disk(self):
    entered, proceed = Event(), Event()
    written = []
    persist = self.manager._EpochsManager__persist_full_data_snapshot
    def delay_old_snapshot(snapshot, *args):
      current = snapshot[SYNC_NODES][self.owner.node_addr][EPCT.CURRENT_EPOCH][EPCT.ID]
      if current == 0:
        entered.set()  # The periodic saver has released EPOCHMON_MUTEX with an old snapshot.
        proceed.wait(timeout=3)
      return persist(snapshot, *args)
    self.log.save_pickle_to_data = lambda data, **kw: written.append(data)
    with patch.object(self.manager, '_EpochsManager__persist_full_data_snapshot', side_effect=delay_old_snapshot):
      saver = Thread(target=self.manager.save_status)
      saver.start()
      self.assertTrue(entered.wait(timeout=2))
      try:
        self.manager._set_dbg_date(self.manager.get_current_date() + timedelta(seconds=self.manager.epoch_length))
        self.manager.maybe_close_epoch()  # Publish the next epoch while the periodic saver is paused.
      finally:
        proceed.set()
        saver.join(timeout=3)
    self.assertFalse(saver.is_alive())
    self.assertEqual(written[-1][SYNC_NODES][self.owner.node_addr][EPCT.CURRENT_EPOCH][EPCT.ID], 1)

  def test_failed_newer_save_keeps_older_pending_generation_eligible(self):
    persist = self.manager._EpochsManager__persist_full_data_snapshot
    with patch.object(self.log, "save_pickle_to_data", side_effect=[None, OSError("disk full"), None]) as save:
      self.assertTrue(persist({"epoch": 1}, 1))
      self.assertFalse(persist({"epoch": 3}, 3))  # The newer snapshot failed to replace generation 1.
      self.assertTrue(persist({"epoch": 2}, 2))  # A delayed but newer-than-disk writer can still recover.
      self.assertFalse(persist({"epoch": 1}, 1))
    self.assertEqual(save.call_count, 3)
    self.assertTrue(all(call.kwargs["raise_on_error"] for call in save.call_args_list))

  def test_legacy_writer_cannot_acknowledge_a_missing_stage(self):
    import tempfile
    from pathlib import Path
    from naeural_core.main.epochs_manager import FN_NAME
    persist = self.manager._EpochsManager__persist_full_data_snapshot
    with tempfile.TemporaryDirectory() as directory:
      def legacy_writer(data, fn, subfolder_path=None):
        staged = Path(directory, fn)
        if data != "failed":
          staged.write_text(data)  # The old SDK returns this filename on either outcome.
        return str(staged)
      self.log.save_pickle_to_data = legacy_writer
      self.assertTrue(persist("first", 1))
      self.assertFalse(persist("failed", 3))
      self.assertTrue(persist("pending", 2))
      self.assertEqual(list(Path(directory).iterdir()), [Path(directory, FN_NAME)])
      self.assertEqual(Path(directory, FN_NAME).read_text(), "pending")

  def test_local_self_rollover_updates_owner_without_recalculating_cached_peer(self):
    os.environ[ct.BASE_CT.EE_EPOCH_INTERVALS_KEY] = "1"
    os.environ[ct.BASE_CT.EE_EPOCH_INTERVAL_SECONDS_KEY] = "60"
    self._build_manager(current_epoch=2)
    remote_addr = "0xREMOTE"
    self.manager._EpochsManager__initialize_new_node(remote_addr)
    remote_state = self.manager._EpochsManager__data[remote_addr]
    remote_state[EPCT.EPOCHS][2] = 123
    remote_state[EPCT.LOCAL_EPOCHS][2] = 124
    saved_payloads = []
    self.log.save_pickle_to_data = lambda data, **kwargs: saved_payloads.append(data)
    epoch_start = self.manager.genesis_date + timedelta(seconds=2 * self.manager.epoch_length)

    for second in (1, 11, 21, 31, 41, 51):
      self.manager.register_local_self_data(self._make_hb(epoch_start + timedelta(seconds=second)))

    self.manager._set_dbg_date(epoch_start + timedelta(seconds=self.manager.epoch_length + 1))
    self.manager.register_local_self_data(
      self._make_hb(epoch_start + timedelta(seconds=self.manager.epoch_length + 1))
    )

    owner_state = self.manager._EpochsManager__data[self.owner.node_addr]
    self.assertGreater(owner_state[EPCT.EPOCHS][2], 0)
    self.assertEqual(owner_state[EPCT.EPOCHS][2], owner_state[EPCT.LOCAL_EPOCHS][2])
    self.assertEqual(
      self.manager.get_node_last_n_epochs(
        self.owner.node_addr, n=1, autocomplete=False
      ),
      {2: owner_state[EPCT.EPOCHS][2]},
    )
    self.assertEqual(remote_state[EPCT.EPOCHS][2], 123)
    self.assertEqual(remote_state[EPCT.LOCAL_EPOCHS][2], 124)
    self.assertTrue(saved_payloads)
    saved_remote = saved_payloads[-1][SYNC_NODES][remote_addr]
    self.assertEqual(saved_remote[EPCT.EPOCHS][2], 123)
    self.assertEqual(saved_remote[EPCT.LOCAL_EPOCHS][2], 124)

  def test_regular_rollover_still_recalculates_cached_peer(self):
    os.environ[ct.BASE_CT.EE_EPOCH_INTERVALS_KEY] = "1"
    os.environ[ct.BASE_CT.EE_EPOCH_INTERVAL_SECONDS_KEY] = "60"
    self._build_manager(current_epoch=2, debug=True)
    remote_addr = "0xREMOTE"
    epoch_start = self.manager.genesis_date + timedelta(seconds=2 * self.manager.epoch_length)

    for second in (1, 11, 21, 31, 41, 51):
      heartbeat = self._make_hb(epoch_start + timedelta(seconds=second))
      self.manager.register_data(self.owner.node_addr, heartbeat)
      self.manager.register_data(remote_addr, heartbeat)

    self.manager._set_dbg_date(epoch_start + timedelta(seconds=self.manager.epoch_length + 1))
    self.manager.register_data(
      self.owner.node_addr,
      self._make_hb(epoch_start + timedelta(seconds=self.manager.epoch_length + 1)),
    )

    remote_state = self.manager._EpochsManager__data[remote_addr]
    self.assertGreater(remote_state[EPCT.EPOCHS][2], 0)
    self.assertEqual(remote_state[EPCT.EPOCHS][2], remote_state[EPCT.LOCAL_EPOCHS][2])

  def test_stress_generator(self):
    genesis = self.manager.genesis_date
    early_ts = genesis + timedelta(seconds=30)
    older_ts = genesis + timedelta(seconds=20)
    self.manager.register_data("0xNODE0", self._make_hb(early_ts))
    self.manager.register_data("0xNODE0", self._make_hb(older_ts))
    self.assertTrue(
      self.manager._EpochsManager__data["0xNODE0"].get(EPCT.CURR_NEEDS_RECALC, False)
    )

    hb_data = self._generate_hb_data(
      N_NODES, N_HEARTBEATS,
      start=genesis + timedelta(seconds=40),
      jitter_seconds=2,
      gap_every=120,
      out_of_order_prob=0.01,
    )
    self.assertEqual(len(hb_data), N_NODES)
    for node_addr, entries in hb_data.items():
      self.assertEqual(len(entries), N_HEARTBEATS)
      self.assertEqual(entries[0][0], node_addr)

  def test_stress_accumulator_vs_legacy(self):
    if os.environ.get(STRESS_TEST_ENV, DEFAULT_STRESS_TEST) != "1":
      self.skipTest(f"Set {STRESS_TEST_ENV}=1 to enable stress test")

    hb_data = self._generate_hb_data(N_NODES, N_HEARTBEATS)
    start_register = time.time()
    for _node_addr, entries in hb_data.items():
      for node_addr, hb in entries:
        self.manager.register_data(node_addr, hb)
    register_time = time.time() - start_register

    start_accum = time.time()
    accum_avails = {}
    for node_addr in hb_data:
      accum_avails[node_addr] = self.manager._EpochsManager__get_accumulated_avail_seconds(node_addr)
    accum_time = time.time() - start_accum

    start_legacy = time.time()
    legacy_avails = {}
    for node_addr in hb_data:
      legacy_avails[node_addr] = self.manager._EpochsManager__calc_node_avail_seconds(
        node_addr, time_between_heartbeats=10
      )
    legacy_time = time.time() - start_legacy

    nodes_needing_recalc = 0
    for node_addr in hb_data:
      needs_recalc = self.manager._EpochsManager__data[node_addr].get(EPCT.CURR_NEEDS_RECALC, False)
      if needs_recalc:
        nodes_needing_recalc += 1
        continue
      self.assertAlmostEqual(legacy_avails[node_addr], accum_avails[node_addr], places=4)
    self.log.P(f"Nodes needing recalc: {nodes_needing_recalc}")

    self.log.P(
      f"Stress timings register={register_time:.2f}s, "
      f"accum_avail={accum_time:.2f}s, legacy_avail={legacy_time:.2f}s"
    )


  def test_cached_stats_remain_detached_while_refresh_is_blocked_or_fails(self):
    node = self.owner.node_addr
    self.assertIn('error', self.manager.get_cached_stats())
    good = {'error': None, node: {'tags': ['original'], 'is_online': False}}
    with patch.object(self.manager, '_EpochsManager__get_stats', return_value=good):
      self.manager.get_stats(force_refresh=True)[node]['tags'].clear()
    self.assertEqual(self.manager.get_cached_stats()[node]['tags'], ['original'])
    entered, proceed = Event(), Event()
    def blocked(**kwargs):
      entered.set()
      proceed.wait(timeout=3)
      return {'error': 'partial build', node: {'tags': ['partial']}}
    with patch.object(self.manager, '_EpochsManager__get_stats', side_effect=blocked):
      worker = Thread(target=self.manager.get_stats, kwargs={'force_refresh': True})
      worker.start()
      self.assertTrue(entered.wait(timeout=2))
      try:
        self.assertEqual(self.manager.get_cached_stats(node_addrs=[node]), {node: good[node]})
        self.assertEqual(self.manager.get_cached_stats(online_only=True), {'error': None})
      finally:
        proceed.set()
        worker.join(timeout=2)
    self.assertEqual(self.manager.get_cached_stats(), good)

  def test_rebuild_rechecks_expiry_after_another_publisher_and_obeys_force(self):
    entered, proceed = Event(), Event()
    def build(**kwargs):
      entered.set()
      proceed.wait(timeout=3)
      return {'error': None, 'node': {'tags': ['complete']}}
    with patch.object(self.manager, '_EpochsManager__get_stats', side_effect=build) as rebuild:
      workers = [Thread(target=self.manager.get_stats) for _ in range(2)]
      for worker in workers:
        worker.start()
      self.assertTrue(entered.wait(timeout=2))
      proceed.set()
      for worker in workers:
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
      self.assertEqual(rebuild.call_count, 1)
      self.manager.get_stats(force_refresh=True)
      self.assertEqual(rebuild.call_count, 2)

  def test_stats_omit_failed_telemetry_while_healthy_rows_refresh(self):
    """Publish usable metadata during one local reader fault.

    Check cold and warm generations, recovery and rollback when the entire refresh fails.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> self.test_stats_omit_failed_telemetry_while_healthy_rows_refresh()  # doctest: +SKIP
    """
    self._build_manager(current_epoch=5)
    node, peer = self.owner.node_addr, "0xPEER"
    self.manager.register_data(peer, self._make_hb(self.manager.get_current_date()))
    self.manager.maybe_update_cached_data(force=True)
    tag = ["first"]
    def read_tags(addr):
      if addr == peer:
        raise ValueError("telemetry reader unavailable")
      return list(tag)
    with patch.object(self.owner, 'get_network_node_tags', side_effect=read_tags):
      for generation in ["first", "second"]:  # Verify both cold and warm cache replacements.
        tag[:] = [generation]
        self.manager.get_stats(force_refresh=True)
        stats = self.manager.get_cached_stats()
        self.assertIsNone(stats['error'])
        self.assertNotIn(peer, stats)
        self.assertEqual(stats[node]['tags'], tag)
    self.manager.get_stats(force_refresh=True)
    self.assertIn(peer, self.manager.get_cached_stats())  # A recovered node rejoins without restarting.
    good = self.manager.get_cached_stats()
    with patch.object(self.manager, 'get_oracle_state', side_effect=RuntimeError('whole refresh failed')):
      self.manager.get_stats(force_refresh=True)
    self.assertEqual(self.manager.get_cached_stats(), good)

  def test_unavailable_display_name_remains_searchable_by_address(self):
    """Preserve text aliases for the public statistics view.

    An unavailable display value from the local adapter falls back to the node address.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> self.test_unavailable_display_name_remains_searchable_by_address()  # doctest: +SKIP
    """
    self._build_manager(current_epoch=5)
    node = self.owner.node_addr
    self.manager.maybe_update_cached_data(force=True)
    for alias in (None, " ", {"name": None}, "workshop"):
      with self.subTest(alias=alias), patch.object(self.owner, 'network_node_eeid', return_value=alias):
        self.manager.get_stats(force_refresh=True)
        row = self.manager.get_cached_stats(online_only=True)[node]
        self.assertEqual(row['alias'], "workshop" if alias == "workshop" else node)

  def test_stalled_snapshot_logs_age_once_per_interval_and_recovers(self):
    node = self.owner.node_addr
    row = {'error': None, node: {'tags': []}}
    with patch('naeural_core.main.epochs_manager.time', return_value=100), patch.object(self.manager, '_EpochsManager__get_stats', return_value=row):
      self.manager.get_stats(force_refresh=True)
    with patch('naeural_core.main.epochs_manager.time', return_value=500), patch.object(self.manager, 'P') as log:
      self.assertEqual(self.manager.get_cached_stats(), row)
      self.manager.get_cached_stats()
      log.assert_called_once()
      self.assertIn('400s', log.call_args.args[0])

  def test_external_references_do_not_mutate_transferred_epoch(self):
    node = self.owner.node_addr
    timestamp = self.manager.get_current_date()
    self.manager.register_data(node, self._make_hb(timestamp))
    external = [self.manager.data[node], self.manager.full_data[SYNC_NODES][node], self.manager.get_full_node_state(node)]
    old_record = self.manager._EpochsManager__data[node][EPCT.CURRENT_EPOCH]
    self.manager._set_dbg_date(timestamp + timedelta(seconds=self.manager.epoch_length))
    self.manager.maybe_close_epoch()
    current = self.manager._EpochsManager__data[node]
    self.assertIs(current[EPCT.LAST_EPOCH], old_record)
    self.assertIsNot(current[EPCT.CURRENT_EPOCH][EPCT.HB_TIMESTAMPS], old_record[EPCT.HB_TIMESTAMPS])
    for view in external:
      view[EPCT.CURRENT_EPOCH][EPCT.HB_TIMESTAMPS].clear()
    self.assertEqual(current[EPCT.LAST_EPOCH][EPCT.HB_TIMESTAMPS], {timestamp})


class TestNetMonDuplicates(unittest.TestCase):
  def setUp(self):
    self.log = Logger(
      lib_name="TEST_NMON",
      base_folder=".",
      app_folder="_local_cache",
      no_folders_no_save=True,
      DEBUG=False,
    )
    self.epoch_manager = _StubEpochManager()
    self.netmon = NetworkMonitor(
      log=self.log,
      node_name="SELF",
      node_addr="0xSELF",
      epoch_manager=self.epoch_manager,
      blockchain_manager=_StubBlockEngine(),
    )

  def _make_hb(self, ts):
    return {
      ct.PAYLOAD_DATA.EE_TIMESTAMP: ts.strftime(ct.HB.TIMESTAMP_FORMAT),
      ct.PAYLOAD_DATA.EE_TIMEZONE: "UTC+0",
      ct.HB.CURRENT_TIME: ts.strftime(ct.HB.TIMESTAMP_FORMAT),
      ct.EE_ID: "EE_NODE",
    }

  def test_aggregate_omits_one_reader_failure_and_bounds_diagnostics(self):
    """Continue aggregate collection when one status reader fails.

    Repeated collection preserves the healthy row and rate-limits the failure diagnostic.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> self.test_aggregate_omits_one_reader_failure_and_bounds_diagnostics()  # doctest: +SKIP
    """
    nodes = ["healthy", "unavailable"]
    def read_status(addr):
      if addr == "unavailable":
        raise RuntimeError("local reader unavailable")
      return {"address": addr}
    with patch.object(self.netmon, "_NetworkMonitor__network_nodes_list", return_value=nodes), \
         patch.object(self.netmon, "network_node_status", side_effect=read_status), patch.object(self.netmon, "P") as log:
      for _ in range(3):
        self.assertEqual(self.netmon.network_nodes_status(), {"healthy": {"address": "healthy"}})
      self.assertEqual(log.call_count, 1)
      self.assertIn("unavailable", log.call_args.args[0])

  def test_register_heartbeat_drops_recent_duplicate(self):
    ts = datetime(2026, 1, 1, 0, 0, 0)
    hb = self._make_hb(ts)
    self.netmon.register_heartbeat("0xNODE1", dict(hb))
    self.netmon.register_heartbeat("0xNODE1", dict(hb))

    stored = self.netmon.get_box_heartbeats("0xNODE1")
    self.assertEqual(len(stored), 1)
    self.assertEqual(len(self.epoch_manager.calls), 1)

  def test_replay_path_preserves_received_time(self):
    ts = datetime(2026, 1, 1, 0, 0, 0)
    hb = self._make_hb(ts)
    hb[ct.HB.RECEIVED_TIME] = "2026-01-01 00:00:05"
    accepted = self.netmon._NetworkMonitor__register_heartbeat(
      "0xNODE2", dict(hb), update_received_time=False
    )

    self.assertTrue(accepted)
    stored = self.netmon.get_box_heartbeats("0xNODE2")
    self.assertEqual(stored[-1][ct.HB.RECEIVED_TIME], "2026-01-01 00:00:05")
