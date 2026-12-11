"""Verify historical Deeploy evidence before taking the worker admission lock."""

import math
import re

from eth_utils import keccak
from ratio1.const.base import EVM_ABI_DATA


STATELESS_MUTATIONS = ("stateless_replacement_v1", "failed_create_replacement_v1")


def signed_components(snapshot, node):
  """Return the distinct runtime identities signed for one historical placement.

  Parameters
  ----------
  snapshot : dict
    Untouched coordinator snapshot.
  node : str
    Exact historical roster key.

  Returns
  -------
  frozenset
    Nonempty pairs of signature and instance ID.

  Examples
  --------
  >>> signed_components({"instances": {"worker": [["APP", "one"]]}}, "worker")
  frozenset({('APP', 'one')})
  """
  items = snapshot["instances"][node]  # Match the exact key the original coordinator dispatched.
  if (not isinstance(items, (list, tuple)) or not items or any(
      not isinstance(item, (list, tuple)) or len(item) != 2 or
      any(not isinstance(value, str) or not value.strip() for value in item) for item in items)):
    raise ValueError("Invalid signed worker component identities.")
  components = frozenset(tuple(item) for item in items)  # Match independently of config grouping or ordering.
  if len(components) != len(items):
    raise ValueError("Ambiguous signed worker component identities.")
  return components


def _signs_record(blockchain, record, signer):
  """Authenticate the entire record against the expected independent signer.

  Parameters
  ----------
  blockchain : object
    Worker signing engine.
  record : dict
    Unchanged signed wire data.
  signer : str
    Expected sender of the historical record.

  Returns
  -------
  bool
    Whether the claimed coordinator signs this exact record.

  Examples
  --------
  >>> _signs_record(blockchain, pointer, coordinator)  # doctest: +SKIP
  True
  """
  return (isinstance(signer, str) and bool(signer) and isinstance(record, dict)
          and record.get("coordinator") == record.get("EE_SENDER") == signer
          and blockchain.verify(record, return_full_info=True).valid)


def _worker_slots(blockchain, roster):
  """Index a signed roster by the canonical addresses used on-chain.

  Parameters
  ----------
  blockchain : object
    Worker signing engine.
  roster : list
    Unchanged roster from a signed operation.

  Returns
  -------
  dict
    Canonical Ethereum addresses mapped to their signed spelling.

  Examples
  --------
  >>> _worker_slots(blockchain, historical_operation['nodes'])  # doctest: +SKIP
  """
  if not isinstance(roster, list) or not roster or any(not isinstance(node, str) or not node for node in roster):
    raise ValueError("Invalid signed deployment roster.")
  slots = {blockchain.node_address_to_eth_address(node).lower(): node for node in roster}
  if len(slots) != len(roster):
    raise ValueError("Ambiguous signed deployment roster.")
  return slots


def verify_terminal_abort(blockchain, operation, name, sender, node_addr):
  """Verify an original coordinator's terminal stateless dispatch for this worker.

  Parameters
  ----------
  blockchain : object
    Worker signing engine for the configured network.
  operation : dict
    Query envelope carrying its untouched terminal snapshot.
  name, sender, node_addr : str
    Pipeline name, authenticated transport sender and receiving worker.

  Returns
  -------
  float or None
    Signed start time for historical STOP dispatch, or no verified query.

  Examples
  --------
  >>> verify_terminal_abort(blockchain, query, name, sender, node)  # doctest: +SKIP
  1730000000
  """
  report = operation["terminal_operation"]
  job, revision = operation.get("job_id"), operation.get("revision")
  if (operation.get("attempt") != "deploy" or type(job) is not int or job <= 0
      or type(revision) is not int or revision < 0
      or not isinstance(operation.get("operation_id"), str) or not operation["operation_id"] or "|" in operation["operation_id"]
      or not _signs_record(blockchain, report, sender)):
    return None
  if (report.get("network") != blockchain.evm_network or report.get("operation_id") != operation["operation_id"]
      or report.get("app_id") != name or type(report.get("job_id")) is not int or report["job_id"] != job
      or type(report.get("target_revision")) is not int or report["target_revision"] != revision
      or report.get("mutation") not in STATELESS_MUTATIONS or report.get("kind") not in ("create", "update")
      or report.get("phase") != "completed" or report.get("outcome") != "failed"
      or report.get("blocked_phase") != "stopping_failed_rollout"
      or (report.get("error") or {}).get("code") != "BLOCKED_OPERATION_ENDED"):
    return None
  planned = _worker_slots(blockchain, report["nodes"])
  dispatched = _worker_slots(blockchain, report["dispatched_nodes"])
  worker = blockchain.node_address_to_eth_address(node_addr).lower()
  # The stateless dispatcher persists intent using the exact plan key before it sends v1 START.
  if (blockchain.node_address_to_eth_address(operation["node_addr"]).lower() != worker
      or not dispatched.keys() <= planned.keys() or worker not in dispatched or dispatched[worker] != planned[worker]
      or not signed_components(report, planned[worker])):
    return None
  phase = "stateless_v1_" if report["mutation"] == STATELESS_MUTATIONS[0] else "failed_create_v1_"
  stop_events = [event["time"] for event in report["events"] if event["phase"] == phase + "stopping_failed_rollout"]
  ended_at = report["updated_at"]
  if (not stop_events or any(type(stamp) not in (int, float) or not math.isfinite(stamp)
                             for stamp in (*stop_events, ended_at)) or min(stop_events) > ended_at):
    return None  # The journal's first write must agree with the signed transition into STOP dispatch.
  return min(stop_events)  # An already dispatched STOP can reach a worker after the coordinator finishes.


def verify_predecessor(blockchain, binding, incoming, prior, node_addr):
  """Verify history anchored to the signer in the worker's own legacy journal.

  Parameters
  ----------
  blockchain : object
    Worker signing engine and configured chain client.
  binding, incoming, prior : dict
    Historical wire proof, proposed replacement and locked snapshot of the local legacy row.
  node_addr : str
    Current signing identity of the worker.

  Returns
  -------
  frozenset or None
    Verified historical component identities, or no proof.

  Examples
  --------
  >>> verify_predecessor(blockchain, binding, incoming, prior, node)  # doctest: +SKIP
  """
  snapshot, pointer = binding["operation"], binding["pointer"]
  historical_node = binding["node_addr"]
  operation = incoming["DEEPLOY_OPERATION"]
  job = operation["job_id"]
  # An enrolled current sender cannot vouch for a different coordinator's old operation.
  if not all(_signs_record(blockchain, record, prior["coordinator"]) for record in (pointer, snapshot)):
    return None
  if (type(job) is not int or job <= 0 or type(snapshot.get("job_id")) is not int or snapshot["job_id"] != job
      or pointer.get("job_id") != str(job) or pointer.get("deleted") is not False
      or snapshot.get("network") != blockchain.evm_network or snapshot.get("app_id") != incoming["NAME"]
      or snapshot.get("owner", "").lower() != incoming["OWNER"].lower()
      or pointer.get("operation_id") != prior["operation_id"] or snapshot.get("operation_id") != prior["operation_id"]
      or type(pointer.get("revision")) is not int or type(snapshot.get("target_revision")) is not int
      or pointer["revision"] != prior["revision"] or snapshot["target_revision"] != prior["revision"]
      or type(operation.get("revision")) is not int or prior["revision"] >= operation["revision"]
      or operation.get("expected_previous_operation_id") not in (None, prior["operation_id"])
      or not isinstance(pointer.get("plan_cid"), str) or not pointer["plan_cid"] or snapshot.get("plan_cid") != pointer["plan_cid"]
      or not isinstance(pointer.get("pipeline_cid"), str) or not pointer["pipeline_cid"]
      or snapshot.get("kind") not in ("create", "update") or snapshot.get("outcome") != "succeeded"
      or snapshot.get("phase") != "completed"):
    return None
  slots = _worker_slots(blockchain, snapshot["nodes"])
  current_eth = blockchain.node_address_to_eth_address(node_addr).lower()
  historical_eth = blockchain.node_address_to_eth_address(historical_node).lower()
  journal_eth = blockchain.node_address_to_eth_address(prior["node_addr"]).lower()
  if slots.get(historical_eth) != historical_node or journal_eth != historical_eth:
    return None  # Admission records the original receiving key. A restart does not rewrite it after a relink.
  if historical_eth != current_eth and (current_eth in slots or not verify_relink(
      blockchain, historical_eth, current_eth, binding["relink"], snapshot["updated_at"], job, snapshot["owner"])):
    return None  # A different old slot cannot replace a worker already in the historical roster.
  return signed_components(snapshot, historical_node)


def verify_relink(blockchain, old, new, locator, publication_time, job_id, job_owner):
  """Verify a canonical same-license relink against the worker's own chain provider.

  The coordinator supplies a transaction hash and an archive block locator.
  The worker checks both locators against chain data and the signed prior timestamp.

  Parameters
  ----------
  blockchain : object
    Worker SDK engine connected to the configured chain.
  old, new : str
    Ethereum identities of the historical slot and this worker.
  locator : dict
    Untrusted transaction hash and historical publication block.
  publication_time : float
    Original coordinator's signed successful operation timestamp.
  job_id : int
    Expected paid job.
  job_owner : str
    Owner signed by the historical coordinator.

  Returns
  -------
  bool
    Whether the historical and current identities are independently bound.

  Examples
  --------
  >>> verify_relink(blockchain, old, new, locator, published, job, owner)  # doctest: +SKIP
  True
  """
  tx_hash, block = locator["tx_hash"], locator["publication_block"]
  if (not isinstance(tx_hash, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", tx_hash)
      or type(block) is not int or block <= 0 or type(publication_time) not in (int, float)
      or not math.isfinite(publication_time)):
    return False
  chain = blockchain._get_web3_vars()  # Use configured network contracts and the SDK provider's bounded RPC reads.
  web3 = chain.w3
  eth = web3.eth
  receipt = eth.get_transaction_receipt(tx_hash)
  relink_block = receipt["blockNumber"]
  if (receipt["status"] != 1 or bytes(receipt["transactionHash"]).hex() != tx_hash[2:].lower()
      or not block < relink_block <= eth.get_block("finalized")["number"]):
    return False  # A pending transaction or a relink preceding signed publication cannot establish continuity.
  published_at = eth.get_block(block)["timestamp"]
  following_at = eth.get_block(block + 1)["timestamp"]
  if not published_at <= publication_time < following_at or eth.get_block(relink_block)["hash"] != receipt["blockHash"]:
    return False  # The provided archive block and receipt must describe the canonical chain.
  old, new = web3.to_checksum_address(old), web3.to_checksum_address(new)
  nd = eth.contract(address=web3.to_checksum_address(chain.nd_contract_address), abi=EVM_ABI_DATA.ND_ABI)
  proxy = eth.contract(address=web3.to_checksum_address(chain.proxy_contract_address), abi=EVM_ABI_DATA.PROXY_ABI)
  historical = proxy.functions.getNodeLicenseDetails(old).call(block_identifier=block)
  license_id, owner = historical[1], historical[2].lower()
  if (type(license_id) is not int or license_id <= 0 or historical[3].lower() != old.lower()
      or historical[9] is not False):
    return False  # A historical key without a valid matching license cannot be assigned a current worker.
  events = {keccak(text=text): parser for text, parser in (
    ("UnlinkNode(address,uint256,address)", nd.events.UnlinkNode()),
    ("LinkNode(address,uint256,address)", nd.events.LinkNode()),
  )}
  transfer_topic = keccak(text="Transfer(address,address,uint256)")  # ERC-721 indexes tokenId as its fourth topic.
  changes = []
  for log in receipt["logs"]:
    if log["address"].lower() != nd.address.lower() or not log["topics"]:
      continue  # Ignore unrelated contracts even if they emit similarly named events.
    topics = log["topics"]
    if bytes(topics[0]) == transfer_topic:
      # The ND SDK ABI lists protocol-specific events. Check the standard topic without trusting a supplied ABI.
      if len(topics) != 4 or int.from_bytes(topics[3], "big") == license_id:
        return False
    event = events.get(bytes(topics[0]))
    if event is not None:
      args = event.process_log(log)["args"]  # Decode only canonical ND events in this finalized transaction.
      if args.get("licenseId", args.get("tokenId")) == license_id:
        changes.append((log["logIndex"], event.event_name, args))
  changes.sort(key=lambda item: item[0])  # Require one ordered unlink/link pair, with no transfer of this license.
  if len(changes) != 2 or changes[0][0] >= changes[1][0] or [item[1] for item in changes] != ["UnlinkNode", "LinkNode"]:
    return False
  removed, linked = [item[2] for item in changes]
  if (removed["owner"].lower() != owner or linked["to"].lower() != owner
      or removed["oldNodeAddress"].lower() != old.lower() or linked["nodeAddress"].lower() != new.lower()):
    return False
  current = blockchain.web3_get_node_info(node_address=new, raise_if_issue=True)
  paid = blockchain.web3_get_job_details(job_id=job_id)
  active = {address.lower() for address in paid["activeNodes"]}
  return (current["isValid"] is True and type(current["licenseId"]) is int and current["licenseId"] == license_id
          and current["owner"].lower() == owner and current["nodeAddress"].lower() == new.lower()
          and blockchain.web3_is_node_licensed(address=old) is False
          and paid["escrowOwner"].lower() == job_owner.lower() and len(active & {old.lower(), new.lower()}) == 1)
