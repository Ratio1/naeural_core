import unittest
from collections import defaultdict, deque
from types import SimpleNamespace

from naeural_core.business.mixins_admin.network_monitor_mixin import (
  NMonConst,
  _NetworkMonitorMixin,
)


class _StubBc:
  def maybe_remove_prefix(self, addr):
    return addr.replace("0xai_", "", 1)


class _StubNetmon:
  all_nodes = ["REMOTE"]

  def __init__(self):
    self.history_calls = []
    self.pipeline_calls = []

  def network_node_eeid(self, addr):
    return "remote-eeid"

  def network_node_history(self, addr, hb_step, minutes, reverse_order):
    self.history_calls.append({
      "addr": addr,
      "hb_step": hb_step,
      "minutes": minutes,
      "reverse_order": reverse_order,
    })
    return {"timestamps": ["2026-05-28 10:00:00"]}

  def network_node_pipelines(self, addr):
    self.pipeline_calls.append(addr)
    return []


class _Requester(_NetworkMonitorMixin):
  def __init__(self):
    self.netmon = _StubNetmon()
    self.bc = _StubBc()
    self.e2_addr = "0xai_SELF"
    self.payloads = []
    self.messages = []

  def P(self, message, **kwargs):
    self.messages.append(message)

  def time(self):
    return 10.0 + len(self.payloads)

  def add_payload_by_fields(self, **kwargs):
    self.payloads.append(kwargs)


class TestNetworkMonitorRequestMixin(unittest.TestCase):

  def test_missing_status_and_optional_uptime_preserve_liveness_alerts(self):
    """Keep active peers under observation while their metadata is unavailable.

    Check an observed outage alongside an unknown liveness reading and then restore both peers.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> self.test_missing_status_and_optional_uptime_preserve_liveness_alerts()  # doctest: +SKIP
    """
    requester = _Requester()
    requester.cfg_supervisor_alert_time, requester.cfg_log_info, requester.address_as_index = 30, True, True
    requester.deque, requester.defaultdict = deque, defaultdict
    _NetworkMonitorMixin.__init__(requester)
    ages = {"remote": 2, "second": 1}
    def status(unavailable):
      unavailable.extend(ages)  # Simulate accepted observations with two unavailable metadata readers.
      return {}
    def last_seen(addr, **kwargs):
      return ages[addr.removeprefix("0xai_")]
    def missing_uptime(**kwargs):
      raise RuntimeError("no uptime metadata")
    requester.netmon = SimpleNamespace(network_nodes_status=status, network_node_last_seen=last_seen,
                                       _add_address_prefix=lambda addr: "0xai_" + addr,
                                       network_node_eeid=lambda addr: addr, network_node_uptime=missing_uptime)
    self.assertEqual(requester._add_to_history(), ({}, []))
    self.assertEqual(requester.active_nodes, {"0xai_remote", "0xai_second"})
    ages.update(remote=70, second=None)  # An offline peer and a peer whose liveness is now unknown.
    alert, lost = requester._supervisor_check()
    self.assertTrue(alert)
    self.assertEqual(lost, {"0xai_remote": {"last_seen_sec": 70, "uptime_sec": None}})
    self.assertTrue(requester.messages)  # Diagnostics complete despite the missing history row.
    ages.update(remote=1, second=2)
    self.assertEqual(requester._supervisor_check(), (False, {}))

  def test_exec_netmon_request_accepts_prefixed_target_addresses(self):
    requester = _Requester()

    requester._exec_netmon_request(
      target_addr="0xai_REMOTE",
      request_type=NMonConst.NMON_CMD_HISTORY,
      request_options={"step": 2, "time_window_hours": 1},
      data={"SDK_REQUEST": "req-1"},
    )

    self.assertEqual(len(requester.payloads), 1)
    self.assertEqual(requester.netmon.history_calls[0]["addr"], "REMOTE")
    self.assertEqual(requester.netmon.history_calls[0]["hb_step"], 2)
    self.assertEqual(requester.payloads[0][NMonConst.NMON_RES_E2_TARGET_ADDR], "REMOTE")
    self.assertEqual(requester.payloads[0][NMonConst.NMON_RES_E2_TARGET_ID], "remote-eeid")
    self.assertEqual(requester.payloads[0]["command_params"]["SDK_REQUEST"], "req-1")

  def test_exec_netmon_request_does_not_respond_for_unknown_nodes(self):
    requester = _Requester()

    requester._exec_netmon_request(
      target_addr="0xai_MISSING",
      request_type=NMonConst.NMON_CMD_LAST_CONFIG,
      data={},
    )

    self.assertEqual(requester.payloads, [])
    self.assertEqual(requester.netmon.pipeline_calls, [])


if __name__ == "__main__":
  unittest.main()
