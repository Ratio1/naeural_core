"""Verify historical Deeploy evidence before taking the worker admission lock."""

import math
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future

from eth_utils import keccak
from ratio1.const.base import EVM_ABI_DATA


STATELESS_MUTATIONS = ("stateless_replacement_v1", "failed_create_replacement_v1")
REVIEWED_TARGET_KEY = "reviewed_target_v1"  # Versioned, authenticated current placement for a reviewed deploy.
RELINK_RESEND_SECONDS = 15  # Leave a successful result available for the coordinator's ten-second cadence.
RELINK_MUTABLE_SECONDS = 30  # Cap the age of every mutable observation, including time spent waiting for later reads.
RELINK_RETRY_SECONDS = 5  # A burst of resends after an RPC failure should start only one new lookup.
RELINK_RESULT_LIMIT = 16  # Only short-lived proofs and retry times are retained.
RELINK_WAITER_SECONDS = 15  # Protect one competing scope across its next ordinary resend.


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
  bool
    Whether the exact original terminal dispatch remains verifiable.

  Examples
  --------
  >>> verify_terminal_abort(blockchain, query, name, sender, node)  # doctest: +SKIP
  True
  """
  report = operation["terminal_operation"]
  job, revision = operation.get("job_id"), operation.get("revision")
  if (operation.get("attempt") != "deploy" or type(job) is not int or job <= 0
      or type(revision) is not int or revision < 0
      or not isinstance(operation.get("operation_id"), str) or not operation["operation_id"] or "|" in operation["operation_id"]
      or not _signs_record(blockchain, report, sender)):
    return False
  if (report.get("network") != blockchain.evm_network or report.get("operation_id") != operation["operation_id"]
      or report.get("app_id") != name or type(report.get("job_id")) is not int or report["job_id"] != job
      or type(report.get("target_revision")) is not int or report["target_revision"] != revision
      or report.get("mutation") not in STATELESS_MUTATIONS or report.get("kind") not in ("create", "update")
      or report.get("phase") != "completed" or report.get("outcome") != "failed"
      or report.get("blocked_phase") != "stopping_failed_rollout"
      or (report.get("error") or {}).get("code") != "BLOCKED_OPERATION_ENDED"):
    return False
  planned = _worker_slots(blockchain, report["nodes"])
  dispatched = _worker_slots(blockchain, report["dispatched_nodes"])
  unconfirmed = _worker_slots(blockchain, report["unconfirmed_nodes"])
  worker = blockchain.node_address_to_eth_address(node_addr).lower()
  # The original dispatcher persists exact roster keys before sending v1 START and retains its shutdown gaps.
  if (blockchain.node_address_to_eth_address(operation["node_addr"]).lower() != worker
      or not set(unconfirmed.values()) <= set(dispatched.values()) <= set(planned.values())
      or worker not in unconfirmed or set(report["instances"]) != set(planned.values())
      or not signed_components(report, planned[worker])):
    return False
  return _terminal_abort_history(report)


def _terminal_abort_history(report):
  """Verify the signed STOP transition before the original terminal event.

  Later snapshots retain the immutable dispatch scope and original events
  even after the initial completion snapshot is overwritten in the ring.

  Parameters
  ----------
  report : dict
    Signed terminal operation for the exact failed stateless rollout.

  Returns
  -------
  bool
    Whether the retained events establish the original STOP and completion order.

  Examples
  --------
  >>> _terminal_abort_history(terminal_operation)  # doctest: +SKIP
  True
  """
  sequence, updated_at, events = report.get("sequence"), report.get("updated_at"), report.get("events")
  if (type(sequence) is not int or sequence <= 0 or type(updated_at) not in (int, float)
      or not math.isfinite(updated_at) or not isinstance(events, list) or not events):
    return False
  prefix = "stateless_v1_" if report["mutation"] == STATELESS_MUTATIONS[0] else "failed_create_v1_"
  stop_phase = prefix + "stopping_failed_rollout"
  previous_sequence, stopping_at, completion_at = 0, None, None
  for event in events:
    if not isinstance(event, dict):
      return False  # The signed history consists of sequenced lifecycle events.
    event_sequence, timestamp, phase = event.get("sequence"), event.get("time"), event.get("phase")
    if (type(event_sequence) is not int or not previous_sequence < event_sequence <= sequence
        or type(timestamp) not in (float, int) or not math.isfinite(timestamp) or not isinstance(phase, str)
        or (completion_at is not None and phase != "completed")
        or (stopping_at is not None and phase not in (stop_phase, "completed"))):
      return False  # The failed stateless STOP path cannot resume dispatch or reopen after completion.
    previous_sequence = event_sequence
    if phase == stop_phase and stopping_at is None:
      stopping_at = timestamp  # Capture the original STOP transition, not a later status update.
    if phase == "completed" and completion_at is None:
      if stopping_at is None or timestamp < stopping_at:
        return False  # The original completion must follow STOP dispatch in sequence and coordinator time.
      completion_at = timestamp
  return completion_at is not None


def verify_predecessor(blockchain, binding, incoming, prior, node_addr):
  """Verify signed history and extract any remote checks still required.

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
  tuple or None
    Signed component identities and optional live authorization arguments.
    Reviewed targets use current placement arguments, legacy locators use relink
    arguments, and direct ownership needs neither. None rejects the history.

  Examples
  --------
  >>> verify_predecessor(blockchain, binding, incoming, prior, node)  # doctest: +SKIP
  """
  snapshot, pointer = binding["operation"], binding["pointer"]
  operation = incoming["DEEPLOY_OPERATION"]
  job = operation["job_id"]
  # An enrolled current sender cannot vouch for a different coordinator's old operation.
  if not all(_signs_record(blockchain, record, prior["coordinator"]) for record in (pointer, snapshot)):
    return None
  # Early published pointers omit plan_cid. The signed successful operation always pins it.
  if (type(job) is not int or job <= 0 or type(snapshot.get("job_id")) is not int or snapshot["job_id"] != job
      or pointer.get("job_id") != str(job) or pointer.get("deleted") is not False
      or snapshot.get("network") != blockchain.evm_network or snapshot.get("app_id") != incoming["NAME"]
      or snapshot.get("owner", "").lower() != incoming["OWNER"].lower()
      or pointer.get("operation_id") != prior["operation_id"] or snapshot.get("operation_id") != prior["operation_id"]
      or type(pointer.get("revision")) is not int or type(snapshot.get("target_revision")) is not int
      or pointer["revision"] != prior["revision"] or snapshot["target_revision"] != prior["revision"]
      or type(operation.get("revision")) is not int or prior["revision"] >= operation["revision"]
      or operation.get("expected_previous_operation_id") not in (None, prior["operation_id"])
      or not isinstance(snapshot.get("plan_cid"), str) or not snapshot["plan_cid"]
      or ("plan_cid" in pointer and pointer["plan_cid"] != snapshot["plan_cid"])
      or not isinstance(pointer.get("pipeline_cid"), str) or not pointer["pipeline_cid"]
      or snapshot.get("kind") not in ("create", "update") or snapshot.get("outcome") != "succeeded"
      or snapshot.get("phase") != "completed"):
    return None
  slots = _worker_slots(blockchain, snapshot["nodes"])
  current_address = blockchain.node_address_to_eth_address(node_addr)
  current_eth = current_address.lower()
  journal_eth = blockchain.node_address_to_eth_address(prior["node_addr"]).lower()
  if REVIEWED_TARGET_KEY in binding:
    target = binding[REVIEWED_TARGET_KEY]
    historical_node = slots.get(journal_eth)  # Only the locally preserved key selects the signed slot.
    if (historical_node is None or current_eth in slots or set(snapshot["instances"]) != set(slots.values())
        or snapshot["app_id"] != prior["app_id"] or operation.get("attempt") != "deploy"
        or not isinstance(target, dict) or set(target) != {"node_addr", "license_id", "license_owner"}
        or target["node_addr"] != node_addr or type(target["license_id"]) is not int or target["license_id"] <= 0
        or not isinstance(target["license_owner"], str) or not re.fullmatch(r"0x[0-9a-fA-F]{40}", target["license_owner"])
        or not re.fullmatch(r"0x[0-9a-fA-F]{40}", snapshot["owner"])):
      return None  # Another signed slot or a mismatched current placement cannot authorize recovery.
    return signed_components(snapshot, historical_node), (
      current_address, target["license_id"], target["license_owner"], job, snapshot["owner"],
    )  # Optional historical locator fields have no bearing on the reviewed claim.
  historical_node = binding["node_addr"]
  historical_eth = blockchain.node_address_to_eth_address(historical_node).lower()
  if slots.get(historical_eth) != historical_node or journal_eth != historical_eth:
    return None  # Admission records the original receiving key. A restart does not rewrite it after a relink.
  components = signed_components(snapshot, historical_node)
  if historical_eth == current_eth:
    return components, None  # The receiving key already owns the signed slot.
  if current_eth in slots or not isinstance(binding.get("relink"), dict):
    return None  # A different old slot needs a locator and cannot replace a signed roster member.
  locator = binding["relink"]
  tx_hash, block = locator.get("tx_hash"), locator.get("publication_block")
  published, owner = snapshot["updated_at"], snapshot["owner"]
  if (not isinstance(tx_hash, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", tx_hash)
      or type(block) is not int or block <= 0 or type(published) not in (int, float) or not math.isfinite(published)
      or not re.fullmatch(r"0x[0-9a-fA-F]{40}", owner)):
    return None  # Only bounded public chain locator fields can cross the asynchronous boundary.
  return components, (historical_eth, current_eth, tx_hash, block, published, job, owner)


def verify_reviewed_target(blockchain, worker, license_id, license_owner, job_id, job_owner):
  """Check live chain authorization for the exact reviewed replacement receiver.

  A reviewed replacement can reach readiness before its new roster is published.
  The coordinator checks the paid execution term and roster size at dispatch and
  publication. The worker verifies its approved license and the paid job owner.

  Parameters
  ----------
  blockchain : object
    Worker SDK engine connected to the configured chain.
  worker, license_owner, job_owner : str
    Current receiver, approved license holder and expected escrow owner.
  license_id, job_id : int
    Approved license ID and paid job identifier.

  Returns
  -------
  float or None
    Monotonic time of the first mutable read if current authorization matches.

  Examples
  --------
  >>> checked_at = verify_reviewed_target(blockchain, worker, license_id, holder, job, owner)  # doctest: +SKIP
  """
  checked_at = time.monotonic()  # Bound the age of both live observations.
  current = blockchain.web3_get_node_info(node_address=worker, raise_if_issue=True)
  if (current.get("isValid") is not True or type(current.get("licenseId")) is not int
      or current["licenseId"] != license_id or current["owner"].lower() != license_owner.lower()
      or current["nodeAddress"].lower() != worker.lower()):
    return None  # This command can use only the exact license approved for this worker.
  paid = blockchain.web3_get_job_details(job_id=job_id)
  return checked_at if paid["escrowOwner"].lower() == job_owner.lower() else None


def verify_relink(blockchain, old, new, tx_hash, block, publication_time, job_id, job_owner):
  """Verify a relink and return the time the mutable license checks began.

  The coordinator supplies a transaction hash and an archive block locator.
  The worker checks both locators against chain data and the signed prior timestamp.

  Parameters
  ----------
  blockchain : object
    Worker SDK engine connected to the configured chain.
  old, new : str
    Ethereum identities of the historical slot and this worker.
  tx_hash : str
    Untrusted relink transaction hash.
  block : int
    Untrusted historical publication block locator.
  publication_time : float
    Original coordinator's signed successful operation timestamp.
  job_id : int
    Expected paid job.
  job_owner : str
    Owner signed by the historical coordinator.

  Returns
  -------
  float or None
    Monotonic time of the first mutable read on success, or None if identity cannot be proved.

  Examples
  --------
  >>> checked_at = verify_relink(blockchain, old, new, tx_hash, block, published, job, owner)  # doctest: +SKIP
  """
  chain = blockchain._get_web3_vars()  # Use configured network contracts and the SDK provider's bounded RPC reads.
  web3 = chain.w3
  eth = web3.eth
  receipt = eth.get_transaction_receipt(tx_hash)
  relink_block = receipt["blockNumber"]
  if (receipt["status"] != 1 or bytes(receipt["transactionHash"]).hex() != tx_hash[2:].lower()
      or not block < relink_block <= eth.get_block("finalized")["number"]):
    return None  # A pending transaction or a relink preceding signed publication cannot establish continuity.
  published_at = eth.get_block(block)["timestamp"]
  following_at = eth.get_block(block + 1)["timestamp"]
  if not published_at <= publication_time < following_at or eth.get_block(relink_block)["hash"] != receipt["blockHash"]:
    return None  # The provided archive block and receipt must describe the canonical chain.
  old, new = web3.to_checksum_address(old), web3.to_checksum_address(new)
  nd = eth.contract(address=web3.to_checksum_address(chain.nd_contract_address), abi=EVM_ABI_DATA.ND_ABI)
  proxy = eth.contract(address=web3.to_checksum_address(chain.proxy_contract_address), abi=EVM_ABI_DATA.PROXY_ABI)
  historical = proxy.functions.getNodeLicenseDetails(old).call(block_identifier=block)
  license_id, owner = historical[1], historical[2].lower()
  if (type(license_id) is not int or license_id <= 0 or historical[3].lower() != old.lower()
      or historical[9] is not False):
    return None  # A historical key without a valid matching license cannot be assigned a current worker.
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
        return None  # A transfer may break continuity for the historical license.
    event = events.get(bytes(topics[0]))
    if event is not None:
      args = event.process_log(log)["args"]  # Decode only canonical ND events in this finalized transaction.
      if args.get("licenseId", args.get("tokenId")) == license_id:
        changes.append((log["logIndex"], event.event_name, args))
  changes.sort(key=lambda item: item[0])  # Require one ordered unlink/link pair, with no transfer of this license.
  if len(changes) != 2 or changes[0][0] >= changes[1][0] or [item[1] for item in changes] != ["UnlinkNode", "LinkNode"]:
    return None  # Multiple or unordered relinks are ambiguous.
  removed, linked = [item[2] for item in changes]
  if (removed["owner"].lower() != owner or linked["to"].lower() != owner
      or removed["oldNodeAddress"].lower() != old.lower() or linked["nodeAddress"].lower() != new.lower()):
    return None  # Both events must identify the proven license owner and worker keys.
  checked_at = time.monotonic()  # Finality has no expiry here. Current job, license, and registry observations do.
  current = blockchain.web3_get_node_info(node_address=new, raise_if_issue=True)
  paid = blockchain.web3_get_job_details(job_id=job_id)
  active = {address.lower() for address in paid["activeNodes"]}
  if (current["isValid"] is True and type(current["licenseId"]) is int and current["licenseId"] == license_id
      and current["owner"].lower() == owner and current["nodeAddress"].lower() == new.lower()
      and blockchain.web3_is_node_licensed(address=old) is False
      and paid["escrowOwner"].lower() == job_owner.lower() and len(active & {old.lower(), new.lower()}) == 1):
    return checked_at
  return None


def coordinator_registered(bc, sender):
  """Read whether a signed command sender belongs to the current oracle registry.

  Parameters
  ----------
  bc : object
    Worker blockchain wrapper providing the live registry.
  sender : str
    Authenticated sender's internal address.

  Returns
  -------
  bool
    Whether the sender is currently registered.

  Examples
  --------
  >>> coordinator_registered(bc, sender)  # doctest: +SKIP
  True
  """
  sender_eth = bc.node_address_to_eth_address(sender).lower()
  return sender_eth in {address.lower() for address in bc.get_eth_oracles()}


class WorkerRelinkVerification:
  """Lease the worker's single relink verifier and pass results to authenticated resends.

  Parameters
  ----------
  None

  Returns
  -------
  WorkerRelinkVerification
    In-process verification state owned by the serial command dispatcher.

  Examples
  --------
  >>> verification = WorkerRelinkVerification()
  """

  def __init__(self):
    """Initialize an empty lease and result table.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> WorkerRelinkVerification()  # doctest: +SKIP
    """
    self._inflight = None  # One reader with no queued work, even while the provider is timing out.
    self._waiting = None  # Reserve the next turn for one other scope without retaining its request.
    self._results = OrderedDict()  # Scoped digest -> positive deadline or failure retry time.

  def take(self, scope, blockchain, bc, sender, network, worker, relink, reviewed_target=None):
    """Consume a fresh result, or start one lookup on an available verifier.

    Parameters
    ----------
    scope : tuple
      Local predecessor and worker scope plus the digest of the authenticated command.
    blockchain, bc : object
      Worker SDK engine and its oracle registry wrapper.
    sender, network, worker : str
      Authenticated sender, chain name and receiving node identity.
    relink : tuple or None
      Verified request for independent relink evidence, or None when only registry auth is needed.
    reviewed_target : tuple or None
      Verified request for an exact current license and paid job owner check.

    Returns
    -------
    float or None
      Single-use monotonic authorization deadline. None leaves the command unapplied.

    Examples
    --------
    >>> deadline = verification.take(scope, engine, bc, sender, network, worker, relink)  # doctest: +SKIP
    """
    now = time.monotonic()
    if self._inflight is not None and not self._inflight[2].is_alive():
      done_scope, future, _ = self._inflight
      self._results[done_scope] = future.result()  # Thread exit guarantees the result is available.
      self._inflight = None
    for key, (expires_at, _) in list(self._results.items()):
      if expires_at <= now:
        del self._results[key]  # Prune stale authorization and expired failure delays alike.
    if len(self._results) > RELINK_RESULT_LIMIT:
      self._results.popitem(last=False)
    if self._waiting is not None and self._waiting[1] <= now:
      self._waiting = None  # An operation that stopped retrying cannot reserve the next turn indefinitely.
    if scope in self._results:
      expires_at, approved = self._results[scope]
      if approved:
        del self._results[scope]  # A successful verification can authorize only this one command admission.
        return expires_at
      return None  # The previous failure still owns the cooldown for this exact request.
    if self._inflight is not None:
      if self._inflight[0] != scope and (self._waiting is None or self._waiting[0] == scope):
        self._waiting = (scope, now + RELINK_WAITER_SECONDS)
      return None  # Let the coordinator resend when this worker can lease its verifier again.
    if self._waiting is not None and self._waiting[0] != scope:
      return None  # A fast failing proof cannot repeatedly take the reader ahead of a competing request.
    future = Future()
    thread = threading.Thread(target=self._check,
                              args=(future, blockchain, bc, sender, network, worker, relink, reviewed_target),
                              name="deeploy-worker-relink", daemon=True)
    thread.start()
    self._waiting = None  # This command used its reserved turn, if it had one.
    self._inflight = (scope, future, thread)
    return None  # Commit requires a later authenticated command on the normal serialized path.

  @staticmethod
  def _check(future, blockchain, bc, sender, network, worker, relink, reviewed_target=None):
    """Resolve chain authorization without accessing any pipeline config or journal state.

    Parameters
    ----------
    future : concurrent.futures.Future
      Single-result handoff to the command dispatcher.
    blockchain, bc : object
      Worker SDK engine and its oracle registry wrapper.
    sender, network, worker : str
      Authenticated sender, chain name and receiving node identity.
    relink : tuple or None
      Independently checked transaction and job scope, if a relink is needed.
    reviewed_target : tuple or None
      Current license and paid job owner to verify for a reviewed replacement.

    Returns
    -------
    None
      Resolves the future with a positive expiry or a retry deadline.

    Examples
    --------
    >>> WorkerRelinkVerification._check(future, engine, bc, sender, network, worker, relink)  # doctest: +SKIP
    """
    checked_at = None
    try:
      if blockchain.evm_network == network and blockchain.address == worker:
        checked_at = time.monotonic()  # Also bound the registry-only path for an already journaled job.
        if relink is not None:
          checked_at = verify_relink(blockchain, *relink) if coordinator_registered(bc, sender) else None
        elif reviewed_target is not None:
          checked_at = verify_reviewed_target(blockchain, *reviewed_target) if coordinator_registered(bc, sender) else None
        if (checked_at is not None and (not coordinator_registered(bc, sender)
            or blockchain.evm_network != network or blockchain.address != worker)):
          checked_at = None  # The final registry read and current identity must agree with the operation.
    except Exception:
      checked_at = None  # An unavailable provider cannot authorize the command; a later resend can retry.
    finally:
      now = time.monotonic()
      # Short waits stay short, and slow live reads can still leave time for the ordinary resend to arrive.
      expires_at = min(checked_at + RELINK_MUTABLE_SECONDS, now + RELINK_RESEND_SECONDS) if checked_at is not None else now
      approved = expires_at > now
      future.set_result((expires_at if approved else now + RELINK_RETRY_SECONDS, approved))
