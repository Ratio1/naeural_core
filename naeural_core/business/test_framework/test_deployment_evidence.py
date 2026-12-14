"""Exercise worker compatibility with signed historical Deeploy dispatch records."""

import hashlib
import tempfile
import time
import unittest
from concurrent.futures import Future
from copy import deepcopy
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from eth_utils import keccak
from ratio1 import Logger
from ratio1.bc import DefaultBlockEngine
from ratio1.const.base import BCct
from web3 import Web3

from naeural_core.business import deployment_evidence as evidence
from naeural_core.business.deployment_lifecycle import (
  DeploymentLifecycle, NEVER_STARTED, OPERATION_KEY, STATELESS_ABORT_QUERY, STATELESS_REPLACEMENT_START,
)
import test_deployment_lifecycle as lifecycle_tests


class HistoricalDeploymentEvidenceTest(unittest.TestCase):
  """Use isolated SDK signers and private worker journals for legacy evidence tests.

  Parameters
  ----------
  methodName : str
    Unit test to execute.

  Returns
  -------
  unittest.TestCase
    A test with one independent worker journal.

  Examples
  --------
  >>> HistoricalDeploymentEvidenceTest('test_direct_predecessor_and_atomic_persistence')  # doctest: +SKIP
  """

  def setUp(self):
    """Create the journal and distinct signing identities before each test.

    Parameters
    ----------
    None

    Returns
    -------
    None
        Each test uses fresh keys and a private journal.

    Examples
    --------
    >>> case.setUp()  # doctest: +SKIP
    """
    temporary = tempfile.TemporaryDirectory()  # Keys and journal are deleted by test cleanup.
    self.addCleanup(temporary.cleanup)
    self.folder = Path(temporary.name)
    self.path = self.folder / "journal.json"
    self.worker, self.previous, self.oracle, self.old_worker = [self.signer(role) for role in (
      "worker", "previous", "oracle", "relinked-worker",
    )]
    self.service = DeploymentLifecycle(self.path, self.worker.address)
    self.job = 231
    self.owner = "0x" + "11" * 20
    self.name = "app"  # Match the existing ConfigManager harness's canonical occupant.

  def signer(self, role):
    """Create a local SDK engine for the worker or a coordinator.

    Parameters
    ----------
    role : str
      Distinct key and logging identity within the test.

    Returns
    -------
    DefaultBlockEngine
      Local signer with Ethereum access disabled.

    Examples
    --------
    >>> case.signer('oracle')  # doctest: +SKIP
    """
    log = Logger("EVD", base_folder=str(self.folder), app_folder=role, no_folders_no_save=True, DEBUG=False)
    return DefaultBlockEngine(name=f"{role}-{self.folder.name}", log=log, eth_enabled=False, verbosity=0,
                              config={"PEM_FILE": str(self.folder / (role + ".pem"))})

  def command(self, revision, signer, suffix, action="start"):
    """Construct a worker config or tracked command using the normal op namespace.

    Parameters
    ----------
    revision : int
      Content revision for the selected attempt.
    signer : DefaultBlockEngine
      Authenticated operation coordinator.
    suffix : str
      Legal hex digit repeated for an isolated operation ID.
    action : str, optional
      Lifecycle action carried by the command.

    Returns
    -------
    dict
      Worker pipeline and its operation metadata.

    Examples
    --------
    >>> case.command(4, case.oracle, 'a')['NAME']  # doctest: +SKIP
    'app'
    """
    operation = hashlib.sha256(signer.address.encode()).hexdigest()[:16] + "-" + suffix * 32
    return {"NAME": self.name, "OWNER": self.owner, "DEEPLOY_SPECS": {
      "job_id": self.job, "revision": revision, "secret_revision": operation + ":deploy",
    }, "PLUGINS": [{"SIGNATURE": "NATIVE_FIXTURE", "INSTANCES": [{"INSTANCE_ID": "one"}]}],
      OPERATION_KEY: {"operation_id": operation, "attempt": "deploy", "revision": revision, "job_id": self.job,
                      "coordinator": signer.address, "peers": [signer.address], "action": action}}

  def deliver(self, config, signer):
    """Apply a transport-authenticated command using the production config handler.

    Parameters
    ----------
    config : dict
      Command already addressed to the test worker.
    signer : DefaultBlockEngine
      Sender identity supplied after the transport's verification boundary.

    Returns
    -------
    dict
      Canonical stream mapping after processing.

    Examples
    --------
    >>> case.deliver(config, case.oracle)  # doctest: +SKIP
    """
    payload = deepcopy(config)  # The handler removes transport and proof metadata in place.
    payload.update(VALIDATED=True, EE_SENDER=signer.address, INITIATOR_ID="oracle-id")
    self.manager.update_config_stream(payload, "oracle-id", "session")
    return self.manager.dct_config_streams

  def handler(self, current):
    """Prepare command processing around the current worker and occupant.

    Parameters
    ----------
    current : dict
      Currently saved configuration, or an empty mapping.

    Returns
    -------
    None
      Installs mocks for ordinary persistence and the local oracle registry.

    Examples
    --------
    >>> case.handler({})  # doctest: +SKIP
    """
    self.manager = lifecycle_tests.DeploymentCommandTest.harness(self.service, current)
    self.manager.owner.blockchain_manager = self.worker
    self.manager.owner.bc = SimpleNamespace(node_address_to_eth_address=self.worker.node_address_to_eth_address,
                                            get_eth_oracles=lambda: [self.oracle.eth_address])
    self.manager.P = self.manager._create_notification = lambda *args, **kwargs: None
    self.manager._check_duplicate_last = lambda **kwargs: False
    self.manager._apply_delta_to_config = lambda base, delta: dict(base, **delta)
    self.manager.keep_good_stream = lambda config: config
    self.manager._save_stream_config = lambda config: None

  def legacy_replacement(self, historical_node, *, legacy_pointer=False):
    """Journal an old tracked placement and supply signed evidence for a new revision.

    Parameters
    ----------
    historical_node : str
      Receiving key of the prior tracked attempt.
    legacy_pointer : bool, optional
      Use the original signed pointer fields and signature envelope from November 2.

    Returns
    -------
    tuple
      Legacy row key and replacement carrying matching signed history.

    Examples
    --------
    >>> case.legacy_replacement(case.worker.address)  # doctest: +SKIP
    """
    previous = self.command(8, self.previous, "1")
    metadata = previous[OPERATION_KEY]
    historical = DeploymentLifecycle(self.path, historical_node)
    historical.admit(previous, self.previous.address, True)
    key = historical.key(metadata)
    historical.records[key].pop("job_id")  # The pre-v1 writer omitted this member even after admitting a tracked config.
    historical.records[key]["status"] = "failed"
    historical._save()
    self.service = DeploymentLifecycle(self.path, self.worker.address)
    self.handler({})  # Reproduce the incident topology where only the old journal owns the name.
    replacement = self.command(15, self.oracle, "2", STATELESS_REPLACEMENT_START)
    pointer = dict(job_id=str(self.job), revision=8, deleted=False, operation_id=metadata["operation_id"],
                   coordinator=self.previous.address, plan_cid="plan", pipeline_cid="pipeline")
    snapshot = dict(job_id=self.job, app_id=self.name, owner=self.owner, target_revision=8, kind="update",
                    coordinator=self.previous.address, network=self.worker.evm_network, nodes=[historical_node],
                    instances={historical_node: [["NATIVE_FIXTURE", "one"]]}, plan_cid="plan",
                    operation_id=metadata["operation_id"], updated_at=1001, phase="completed", outcome="succeeded")
    if legacy_pointer:
      # The original writer's public pointer lacked plan_cid and the versioned signing marker.
      del pointer["plan_cid"]
      for record in (pointer, snapshot):
        record[BCct.SIGN_CANON_V] = self.previous.SIGN_CANON_V_LEGACY
    self.previous.sign(pointer, add_data=True, use_digest=True)
    self.previous.sign(snapshot, add_data=True, use_digest=True)
    if legacy_pointer:
      for record in (pointer, snapshot):
        del record[BCct.SIGN_CANON_V]  # The v1 algorithm does not hash the marker.
    replacement[OPERATION_KEY]["predecessor"] = dict(pointer=pointer, operation=snapshot, node_addr=historical_node)
    return key, replacement

  def test_direct_predecessor_and_atomic_persistence(self):
    """Persist both rows together even if directory acknowledgement has to be retried.

    Parameters
    ----------
    None

    Returns
    -------
    None
      Both the rejected local write and the restarted completed admission are verified.

    Examples
    --------
    >>> case.test_direct_predecessor_and_atomic_persistence()  # doctest: +SKIP
    """
    key, incoming = self.legacy_replacement(self.worker.address)
    occupied = self.command(8, self.previous, "1")
    occupied["DEEPLOY_SPECS"].pop("job_id")  # Some older config files also lack the job field.
    occupied[OPERATION_KEY].pop("job_id")
    self.handler(occupied)
    replacement_key = self.service.key(incoming[OPERATION_KEY])
    with patch.object(self.service, "_save", side_effect=OSError("file sync failed")):
      with self.assertRaises(OSError):
        self.deliver(incoming, self.oracle)
    self.assertNotIn("job_id", self.service.records[key])
    self.assertTrue(self.service.records[key]["active"])
    self.assertNotIn(replacement_key, self.service.records)
    self.assertEqual(self.manager.dct_config_streams[self.name], occupied)
    with patch.object(self.service, "_sync_journal_directory", side_effect=OSError("directory sync failed")):
      with self.assertRaises(OSError):
        self.deliver(incoming, self.oracle)
    self.assertTrue(self.service.records[key]["active"])
    self.assertNotIn(replacement_key, self.service.records)
    self.service = DeploymentLifecycle(self.path, self.worker.address)
    self.assertEqual(self.service.records[key]["job_id"], self.job)  # Renamed file contains both parts of the transaction.
    self.assertFalse(self.service.records[key]["active"])
    self.assertTrue(self.service.records[replacement_key]["stateless_replacement"])
    self.handler(occupied)
    different = deepcopy(incoming)
    different["PLUGINS"][0]["INSTANCES"][0]["INSTANCE_ID"] = "different"
    self.assertEqual(self.deliver(different, self.oracle)[self.name], occupied)  # A retry cannot invent a new component.
    applied = self.deliver(incoming, self.oracle)[self.name]  # The retry can finish the interrupted config write.
    self.assertEqual(applied[OPERATION_KEY]["action"], "start")
    self.assertNotIn("predecessor", applied[OPERATION_KEY])

  def test_legacy_proof_rechecks_scope_and_occupancy(self):
    """Refuse wrong authority, placement, components, and a changed local identity.

    Parameters
    ----------
    None

    Returns
    -------
    None
      Each negative control leaves the canonical config and original row untouched.

    Examples
    --------
    >>> case.test_legacy_proof_rechecks_scope_and_occupancy()  # doctest: +SKIP
    """
    key, incoming = self.legacy_replacement(self.worker.address)
    for field, value in (("owner", "another-owner"), ("target_revision", 9), ("job_id", self.job + 1),
                         ("instances", {self.worker.address: [["WRONG", "one"]]}), ("nodes", [self.old_worker.address])):
      with self.subTest(field=field):
        command = deepcopy(incoming)
        changed = command[OPERATION_KEY]["predecessor"]["operation"]
        changed[field] = value
        self.previous.sign(changed, add_data=True, use_digest=True)
        self.assertEqual(self.deliver(command, self.oracle)[self.name], {})
    command = deepcopy(incoming)
    pointer = command[OPERATION_KEY]["predecessor"]["pointer"]
    self.oracle.sign(pointer, add_data=True, use_digest=True)  # The current coordinator cannot self-assert old placement.
    self.assertEqual(self.deliver(command, self.oracle)[self.name], {})
    self.assertEqual(len(self.service.records), 1)
    self.assertNotIn("job_id", self.service.records[key])

    def occupants_changed(*args):
      """Simulate a newer local journal revision during the remote verification round trip.

      Parameters
      ----------
      *args : tuple
        Arguments of the out-of-lock verifier.

      Returns
      -------
      tuple
        Otherwise valid component identities and no relink returned by verification.

      Examples
      --------
      >>> occupants_changed()
      (frozenset({('NATIVE_FIXTURE', 'one')}), None)
      """
      with self.service.lock:
        self.service.records[key]["revision"] = 16  # A newer identity appears before final fsync.
      return frozenset({("NATIVE_FIXTURE", "one")}), None

    with patch.dict(self.manager.update_config_stream.__globals__, verify_predecessor=occupants_changed):
      self.assertEqual(self.deliver(incoming, self.oracle)[self.name], {})
    self.assertNotIn("job_id", self.service.records[key])
    self.assertTrue(self.service.records[key]["active"])

  def test_original_pointer_uses_the_plan_in_the_signed_published_operation(self):
    """Use the November 2 pointer shape through ordinary replacement dispatch.

    Parameters
    ----------
    None

    Returns
    -------
    None
      Accept the signed old shape while refusing absent or contradictory plan provenance.

    Examples
    --------
    >>> case.test_original_pointer_uses_the_plan_in_the_signed_published_operation()  # doctest: +SKIP
    """
    key, incoming = self.legacy_replacement(self.worker.address, legacy_pointer=True)
    for member, value in (("operation", None), ("pointer", None), ("pointer", "conflicting-plan")):
      with self.subTest(member=member, value=value):
        command = deepcopy(incoming)
        record = command[OPERATION_KEY]["predecessor"][member]
        record["plan_cid"] = value
        self.previous.sign(record, add_data=True, use_digest=True)
        self.assertEqual(self.deliver(command, self.oracle)[self.name], {})
        self.assertNotIn("job_id", self.service.records[key])
    self.assertEqual(self.deliver(incoming, self.oracle)[self.name][OPERATION_KEY]["revision"], 15)
    self.assertEqual(self.service.records[key]["job_id"], self.job)

  def test_relinked_slot_requires_independent_chain_evidence_and_original_local_key(self):
    """Bind only the receiving current key proved to have inherited the original local slot.

    Parameters
    ----------
    None

    Returns
    -------
    None
      Only a verified relink from the historically stamped row admits the replacement.

    Examples
    --------
    >>> case.test_relinked_slot_requires_independent_chain_evidence_and_original_local_key()  # doctest: +SKIP
    """
    key, incoming = self.legacy_replacement(self.old_worker.address)
    locator = {"tx_hash": "0x" + "00" * 32, "publication_block": 100}
    incoming[OPERATION_KEY]["predecessor"]["relink"] = locator
    with patch.object(evidence, "verify_relink", return_value=None) as check, patch.object(evidence, "RELINK_RETRY_SECONDS", 0):
      self.assertEqual(self.deliver(incoming, self.oracle)[self.name], {})
      self.join_relink_verifier()
      check.assert_called_once()
    with patch.object(evidence, "verify_relink", side_effect=lambda *args: time.monotonic()) as check:
      self.service.records[key]["node_addr"] = self.worker.address
      self.assertEqual(self.deliver(incoming, self.oracle)[self.name], {})
      check.assert_not_called()  # This signature says the current worker was absent from the original roster.
      self.service.records[key]["node_addr"] = self.old_worker.address
      self.assertEqual(self.deliver(incoming, self.oracle)[self.name], {})  # A lookup alone cannot admit a config.
      self.join_relink_verifier()
      self.assertEqual(self.deliver(incoming, self.oracle)[self.name][OPERATION_KEY]["revision"], 15)
      check.assert_called_once_with(self.worker, self.old_worker.eth_address.lower(), self.worker.eth_address.lower(),
                                    locator["tx_hash"], locator["publication_block"], 1001, self.job, self.owner)

  def reviewed_replacement(self):
    """Prepare a reviewed start and the corresponding current-license fixture.

    Parameters
    ----------
    None

    Returns
    -------
    tuple
      Legacy row key, replacement command and mutable current license.

    Examples
    --------
    >>> key, command, license_info = case.reviewed_replacement()  # doctest: +SKIP
    """
    key, incoming = self.legacy_replacement(self.old_worker.address)
    proof = incoming[OPERATION_KEY]["predecessor"]
    del proof["node_addr"]  # The coordinator does not nominate an old slot.
    holder = "0x" + "23" * 20
    proof[evidence.REVIEWED_TARGET_KEY] = {"node_addr": self.worker.address, "license_id": 83, "license_owner": holder}
    license_info = dict(isValid=True, licenseId=83, owner=holder, nodeAddress=self.worker.eth_address)
    self.worker.web3_get_node_info = lambda node_address, **_kwargs: license_info
    # The new receiver is absent from the last published placement.
    self.worker.web3_get_job_details = lambda job_id: dict(escrowOwner=self.owner, activeNodes=[self.old_worker.eth_address])
    return key, incoming, license_info

  def test_reviewed_start_uses_journal_slot_and_survives_locator_arrival_and_restart(self):
    """Admit a reviewed start against its local slot without consulting archive history.

    Parameters
    ----------
    None

    Returns
    -------
    None
      The authorized resend backfills the stamped row and recovers after a config write failure.

    Examples
    --------
    >>> case.test_reviewed_start_uses_journal_slot_and_survives_locator_arrival_and_restart()  # doctest: +SKIP
    """
    key, incoming, current = self.reviewed_replacement()
    proof = incoming[OPERATION_KEY]["predecessor"]
    other_slot = self.signer("unrelated-slot").address
    snapshot = proof["operation"]
    snapshot["nodes"].append(other_slot)  # Identical replica components cannot identify the original slot.
    snapshot["instances"][other_slot] = [["NATIVE_FIXTURE", "one"]]
    self.previous.sign(snapshot, add_data=True, use_digest=True)
    incoming["TIME"] = "2026-01-01 00:00:00.000000"
    resent = deepcopy(incoming)
    resent["TIME"] = "2026-01-01 00:00:10.000000"
    resent["SESSION_ID"] = "new-transport-session"
    # Compatibility metadata can arrive late and cannot select a different historical slot for this worker.
    resent[OPERATION_KEY]["predecessor"].update(
      node_addr=other_slot, relink={"tx_hash": "0x" + "00" * 32, "publication_block": 100},
    )
    with (patch.object(evidence, "verify_relink", side_effect=AssertionError("archive used")) as archive,
          patch.object(self.worker, "web3_get_node_info", return_value=current) as license_read):
      self.assertEqual(self.deliver(incoming, self.oracle)[self.name], {})
      self.join_relink_verifier()
      with patch.object(self.manager, "_save_stream_config", side_effect=OSError("interrupted config write")):
        with self.assertRaises(OSError):
          self.deliver(resent, self.oracle)
      archive.assert_not_called()
      license_read.assert_called_once_with(node_address=self.worker.eth_address, raise_if_issue=True)
    self.service = DeploymentLifecycle(self.path, self.worker.address)
    self.assertEqual(self.service.records[key]["job_id"], self.job)
    self.assertEqual(self.service.records[key]["node_addr"], self.old_worker.address)
    self.assertFalse(self.service.records[key]["active"])
    self.assertTrue(self.service.records[self.service.key(incoming[OPERATION_KEY])]["active"])
    self.handler({})
    applied = self.deliver(resent, self.oracle)[self.name]
    self.assertEqual(applied[OPERATION_KEY]["action"], "start")
    self.assertNotIn("predecessor", applied[OPERATION_KEY])

  def test_reviewed_start_rejects_conflicting_roster_and_current_scope(self):
    """Keep the original row active when signed occupancy or current authorization conflicts.

    Parameters
    ----------
    None

    Returns
    -------
    None
      A historical slot collision, a mismatched license and a changed configuration cannot share authorization.

    Examples
    --------
    >>> case.test_reviewed_start_rejects_conflicting_roster_and_current_scope()  # doctest: +SKIP
    """
    key, incoming, current = self.reviewed_replacement()
    for conflicting_node in (self.worker.address, self.old_worker.address):
      command = deepcopy(incoming)
      snapshot = command[OPERATION_KEY]["predecessor"]["operation"]
      snapshot["nodes"].append(conflicting_node)  # The receiver cannot claim a different slot or an ambiguous roster.
      snapshot["instances"][conflicting_node] = [["NATIVE_FIXTURE", "one"]]
      self.previous.sign(snapshot, add_data=True, use_digest=True)
      self.assertEqual(self.deliver(command, self.oracle)[self.name], {})
    for field, value in (("job_id", self.job + 1), ("owner", "0x" + "13" * 20),
                         ("app_id", "another-app"), ("target_revision", 9),
                         ("instances", {self.old_worker.address: [["WRONG", "one"]]})):
      with self.subTest(field=field):
        command = deepcopy(incoming)
        snapshot = command[OPERATION_KEY]["predecessor"]["operation"]
        snapshot[field] = value
        self.previous.sign(snapshot, add_data=True, use_digest=True)  # A genuine old signature must also match local scope.
        self.assertEqual(self.deliver(command, self.oracle)[self.name], {})
    command = deepcopy(incoming)
    command[OPERATION_KEY]["predecessor"][evidence.REVIEWED_TARGET_KEY]["node_addr"] = self.old_worker.address
    self.assertEqual(self.deliver(command, self.oracle)[self.name], {})  # A signed send to a different target is insufficient.
    with patch.object(evidence, "RELINK_RETRY_SECONDS", 0):
      current["licenseId"] += 1
      self.assertEqual(self.deliver(incoming, self.oracle)[self.name], {})
      self.join_relink_verifier()
      current["licenseId"] -= 1
      self.assertEqual(self.deliver(incoming, self.oracle)[self.name], {})  # Start a new RPC check after the mismatch.
      self.join_relink_verifier()
    changed = deepcopy(incoming)
    changed["PLUGINS"][0]["INSTANCES"][0]["TIME"] = "configured value"
    self.assertEqual(self.deliver(changed, self.oracle)[self.name], {})  # Nested config remains part of the proof scope.
    self.join_relink_verifier()
    self.assertTrue(self.service.records[key]["active"])
    self.assertNotIn("job_id", self.service.records[key])
    self.assertEqual(self.deliver(incoming, self.oracle)[self.name][OPERATION_KEY]["revision"], 15)

  def join_relink_verifier(self):
    """Wait for the test worker's single leased proof task to finish.

    Parameters
    ----------
    None

    Returns
    -------
    None
      The serialized path can now read the completed result on a resend.

    Examples
    --------
    >>> case.join_relink_verifier()  # doctest: +SKIP
    """
    thread = self.manager._relink_verification._inflight[2]
    thread.join(timeout=3)
    self.assertFalse(thread.is_alive())

  def test_relink_defers_cold_registry_and_a_stop_fences_the_result(self):
    """Keep the command path available while checking authorization and fence a canceled proof.

    Parameters
    ----------
    None

    Returns
    -------
    None
      Duplicate starts share one RPC lease, the STOP is durable and no replay changes the predecessor.

    Examples
    --------
    >>> case.test_relink_defers_cold_registry_and_a_stop_fences_the_result()  # doctest: +SKIP
    """
    key, incoming = self.legacy_replacement(self.old_worker.address)
    incoming[OPERATION_KEY]["predecessor"]["relink"] = {"tx_hash": "0x" + "00" * 32, "publication_block": 100}
    started, release = Event(), Event()

    def registry():
      """Block the synthetic registry while the main test sends other commands.

      Parameters
      ----------
      None

      Returns
      -------
      list
        The registered test oracle once the caller releases the provider.

      Examples
      --------
      >>> registry()  # doctest: +SKIP
      """
      started.set()
      if not release.wait(3):
        raise TimeoutError("synthetic registry remained blocked")
      return [self.oracle.eth_address]

    self.manager.owner.bc.get_eth_oracles = registry
    with patch.object(evidence, "verify_relink", side_effect=lambda *args: time.monotonic()) as check:
      self.deliver(incoming, self.oracle)
      try:
        self.assertTrue(started.wait(1))
        for _ in range(3):
          self.assertEqual(self.deliver(incoming, self.oracle)[self.name], {})
        check.assert_not_called()  # There was only one registry read in flight ahead of the chain proof.
        stop = {"NAME": self.name, OPERATION_KEY: dict(incoming[OPERATION_KEY], action="stop")}
        self.deliver(stop, self.oracle)
      finally:
        release.set()
        self.join_relink_verifier()
      check.assert_called_once()
      self.assertEqual(self.deliver(incoming, self.oracle)[self.name], {})
    self.assertTrue(self.service.records[key]["active"])
    self.assertNotIn("job_id", self.service.records[key])
    self.assertEqual(self.service.records[self.service.key(stop[OPERATION_KEY])]["stop_disposition"], NEVER_STARTED)

  def test_relink_checks_the_canonical_transaction_and_archived_license(self):
    """Use a deterministic SDK RPC fixture for independent license and transaction verification.

    Parameters
    ----------
    None

    Returns
    -------
    None
      The same operation admits only with intact history, registration and finalized chain evidence.

    Examples
    --------
    >>> case.test_relink_checks_the_canonical_transaction_and_archived_license()  # doctest: +SKIP
    """
    old, new = self.old_worker.eth_address, self.worker.eth_address
    owner = "0x" + "22" * 20
    nd_address, proxy_address = "0x" + "33" * 20, "0x" + "44" * 20
    tx_hash, block_hash = b"\x54" * 32, b"\x71" * 32
    locator = {"tx_hash": "0x" + tx_hash.hex(), "publication_block": 100}
    unlink = keccak(text="UnlinkNode(address,uint256,address)")
    link = keccak(text="LinkNode(address,uint256,address)")
    transfer = keccak(text="Transfer(address,address,uint256)")
    license_id = 638
    logs = [
      dict(logIndex=3, address=nd_address, topics=[unlink], args=dict(licenseId=license_id, owner=owner, oldNodeAddress=old)),
      dict(logIndex=7, address=nd_address, topics=[link], args=dict(licenseId=license_id, to=owner, nodeAddress=new)),
    ]
    archive = [None, license_id, owner, old, None, None, None, None, None, False]
    receipt = dict(status=1, transactionHash=tx_hash, blockNumber=180, blockHash=block_hash, logs=logs)
    blocks = {100: {"timestamp": 1000}, 101: {"timestamp": 1002}, 180: {"hash": block_hash}, "finalized": {"number": 200}}
    parser = lambda event: SimpleNamespace(event_name=event, process_log=lambda record: record)
    nd = SimpleNamespace(address=nd_address, events=SimpleNamespace(
      UnlinkNode=lambda: parser("UnlinkNode"), LinkNode=lambda: parser("LinkNode"),
    ))
    proxy = SimpleNamespace(functions=SimpleNamespace(getNodeLicenseDetails=lambda key: SimpleNamespace(
      call=lambda block_identifier: archive if key == old and block_identifier == 100 else (),
    )))
    contracts = {nd_address: nd, proxy_address: proxy}
    eth = SimpleNamespace(get_transaction_receipt=lambda _: receipt, get_block=blocks.__getitem__,
                         contract=lambda address, abi: contracts[address.lower()])
    chain = SimpleNamespace(w3=SimpleNamespace(eth=eth, to_checksum_address=Web3.to_checksum_address),
                            nd_contract_address=nd_address, proxy_contract_address=proxy_address)
    current = dict(isValid=True, licenseId=license_id, owner=owner, nodeAddress=new)
    paid = dict(activeNodes=[new], escrowOwner=self.owner)
    blockchain = SimpleNamespace(_get_web3_vars=lambda: chain, web3_get_node_info=lambda **_: current,
                                 web3_is_node_licensed=lambda **_: False, web3_get_job_details=lambda **_: paid)
    verify = lambda: evidence.verify_relink(blockchain, old, new, locator["tx_hash"], locator["publication_block"],
                                          1001, self.job, self.owner)
    self.assertTrue(verify())
    for data, invalid in ((blocks["finalized"], {"number": 179}), (blocks[180], {"hash": b"\x72" * 32}),
                          (blocks[100], {"timestamp": 1002}), (current, {"licenseId": license_id + 1}),
                          (paid, {"activeNodes": [new, old]}), (logs[0], {"address": proxy_address})):
      with patch.dict(data, invalid):
        self.assertFalse(verify())
    logs.append(dict(logIndex=5, address=nd_address, topics=[transfer, b"\0" * 32, b"\0" * 32, license_id.to_bytes(32, "big")]))
    self.assertFalse(verify())  # Transfer of the historical license cannot be bundled into a permitted relink.
    logs.pop()
    archive[1] = license_id + 1
    self.assertFalse(verify())  # Matching current registration alone cannot supply historical ownership.

  def test_relink_expiry_allows_normal_resend_and_caps_mutable_age(self):
    """Measure proof deadlines against a deterministic clock and a delayed series of live reads.

    Parameters
    ----------
    None

    Returns
    -------
    None
      A relay at the ordinary cadence can use the proof after a delay in live reads.

    Examples
    --------
    >>> case.test_relink_expiry_allows_normal_resend_and_caps_mutable_age()  # doctest: +SKIP
    """
    self.handler({})
    bc = self.manager.owner.bc
    network, worker = self.worker.evm_network, self.worker.address
    for finished, expected in ((12, (27, True)), (22, (37, True)), (37, (40, True)), (40, (45, False))):
      with self.subTest(finished=finished):
        future = Future()
        # All live-read durations are measured from tick 10, regardless of earlier archive latency.
        with patch.object(evidence, "verify_relink", return_value=10), patch.object(evidence.time, "monotonic", return_value=finished):
          evidence.WorkerRelinkVerification._check(future, self.worker, bc, self.oracle.address, network, worker, ())
        self.assertEqual(future.result(), expected)

  def test_new_unseen_abort_fences_delay_and_retries_delivery(self):
    """Sign a durable never-started abort before a late start can reach an occupied name.

    Parameters
    ----------
    None

    Returns
    -------
    None
      The prior workload stays configured and a restart retains the exact fence and receipt.

    Examples
    --------
    >>> case.test_new_unseen_abort_fences_delay_and_retries_delivery()  # doctest: +SKIP
    """
    prior = self.command(8, self.oracle, "3")
    self.service.admit(prior, self.oracle.address, True)
    self.handler(prior)
    replacement = self.command(14, self.oracle, "4", STATELESS_REPLACEMENT_START)
    stop = {"NAME": self.name, OPERATION_KEY: dict(replacement[OPERATION_KEY], action="stop")}
    key = self.service.key(stop[OPERATION_KEY])
    # An explicit wrong worker is rejected even when the authenticated operation ID is otherwise valid.
    wrong_target = {"NAME": self.name, OPERATION_KEY: dict(stop[OPERATION_KEY], node_addr=self.old_worker.address)}
    self.deliver(wrong_target, self.oracle)
    self.assertNotIn(key, self.service.records)
    self.deliver(stop, self.oracle)
    self.assertEqual(self.service.records[key]["stop_disposition"], NEVER_STARTED)
    self.service = DeploymentLifecycle(self.path, self.worker.address)  # Restart before any publication.
    self.handler(prior)
    self.deliver(stop, self.oracle)
    current = self.deliver(replacement, self.oracle)[self.name]
    self.assertEqual(current, prior)
    writes = []
    self.service.publish(lambda _key, report, **_: writes.append(report) or True, self.worker.sign)
    report = next(item for item in writes if item["operation_id"] == stop[OPERATION_KEY]["operation_id"])
    self.assertTrue(self.oracle.verify(report, return_full_info=True).valid)
    self.assertEqual((report["status"], report["instances"], report["stop_disposition"]), ("stopped", [], NEVER_STARTED))

  def test_historical_query_classifies_only_the_pristine_abort(self):
    """Recover an untouched stateless abort across clock skew and terminal snapshot rotation.

    Parameters
    ----------
    None

    Returns
    -------
    None
      Negative evidence leaves every row unchanged until the exact historical query arrives.

    Examples
    --------
    >>> case.test_historical_query_classifies_only_the_pristine_abort()  # doctest: +SKIP
    """
    prior = self.command(8, self.oracle, "5")
    self.service.admit(prior, self.oracle.address, True)
    current = self.command(14, self.oracle, "6", STATELESS_REPLACEMENT_START)
    operation = current[OPERATION_KEY]
    target = self.worker.address
    events = [{"phase": "stateless_v1_stopping_failed_rollout", "time": 20, "sequence": 15},
              {"phase": "completed", "time": 30, "sequence": 17},
              {"phase": "completed", "time": 60, "sequence": 30}]
    scope = dict(job_id=self.job, app_id=self.name, target_revision=14, kind="update", network=self.worker.evm_network,
                 operation_id=operation["operation_id"], coordinator=self.oracle.address, nodes=[target],
                 dispatched_nodes=[target], instances={target: [["NATIVE_FIXTURE", "one"]]}, phase="completed", outcome="failed",
                 mutation="stateless_replacement_v1", blocked_phase="stopping_failed_rollout",
                 error={"code": "BLOCKED_OPERATION_ENDED"}, updated_at=59.999, sequence=30,
                 unconfirmed_nodes=[target], events=events)
    self.oracle.sign(scope, add_data=True, use_digest=True)
    query = {"NAME": self.name, OPERATION_KEY: dict(operation, action=STATELESS_ABORT_QUERY, terminal_operation=scope, node_addr=target)}
    self.handler(prior)
    self.deliver(query, self.oracle)  # The status request cannot create an attempt or remove an unrelated app.
    self.assertEqual(len(self.service.records), 1)
    stop = {"NAME": self.name, OPERATION_KEY: dict(operation, action="stop")}
    self.service.admit(stop, self.oracle.address, True)  # Exercise the historical behavior before scoped STOP support.
    key = self.service.key(operation)
    row = self.service.records[key]
    row["updated_at"] = 19.999  # The worker may be behind the coordinator when the STOP is delivered.
    row["active"] = True  # An empty active/stopped legacy row cannot supply the private pristine abort evidence.
    row["status"] = "stopped"
    self.deliver(query, self.oracle)
    self.assertNotIn("stop_disposition", row)
    writes = []
    self.service.publish(lambda _key, report, **_: writes.append(report) or True, self.worker.sign)
    self.assertTrue(all(report["operation_id"] != operation["operation_id"] for report in writes))
    row["active"] = False
    row["status"] = "stopping"
    row["retired_operation_id"] = "synthetic-retirement"
    self.deliver(query, self.oracle)
    self.assertNotIn("stop_disposition", row)
    del row["retired_operation_id"]
    # A previous delivery or an exact surviving config contradicts a pristine restored row.
    with patch.dict(self.service._delivery_receipts, {key: {"ready": [1, 21, "digest"]}}):
      self.deliver(query, self.oracle)
      self.assertNotIn("stop_disposition", row)
    with patch.dict(self.manager.dct_config_streams, {self.name: current}):
      self.deliver(query, self.oracle)
      self.assertNotIn("stop_disposition", row)
    for field, value in (("dispatched_nodes", [self.old_worker.address]), ("unconfirmed_nodes", [self.old_worker.address]),
                         ("mutation", None), ("events", events[1:]), ("events", events[:1]),
                         ("events", [events[1], events[0], events[2]]), ("sequence", 16),
                         ("events", [events[0], dict(events[1], time=19), events[2]]),
                         ("events", [events[0], dict(phase="waiting_for_readiness", time=21, sequence=16), *events[1:]]),
                         ("events", [events[0], events[1], dict(events[2], phase="waiting_for_readiness")])):
      with self.subTest(field=field, value=value):
        wrong_scope = deepcopy(query)
        modified = wrong_scope[OPERATION_KEY]["terminal_operation"]
        modified[field] = value
        self.oracle.sign(modified, add_data=True, use_digest=True)
        self.deliver(wrong_scope, self.oracle)
        self.assertNotIn("stop_disposition", self.service.records[key])
    self.assertEqual(self.deliver(query, self.oracle)[self.name], prior)
    self.assertEqual(self.service.records[key]["stop_disposition"], NEVER_STARTED)
