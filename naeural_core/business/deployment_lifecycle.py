"""Node-owned deployment observations and durable, attempt-scoped aborts.

The coordinator identity is the authenticated command sender. This module does
not elect coordinators or serialize competing oracles. Its journal only protects
one node against replay of a deployment attempt that it has already stopped.
"""
import base64
import hashlib
import hmac
import json
import math
import os
import re
import tempfile
import threading
import time
import uuid
from copy import deepcopy


OPERATION_KEY = "DEEPLOY_OPERATION"
SERVICE_KEY = "deeploy_lifecycle"
STATELESS_REPLACEMENT_START = "start_stateless_replacement_v1"
FORCE_EDIT_START = "start_force_edit_v1"
REPLACEMENT_STARTS = (STATELESS_REPLACEMENT_START, FORCE_EDIT_START)
STATELESS_ABORT_QUERY = "query_stateless_abort_v1"
NEVER_STARTED = "never_started"
OBSERVATION_HKEY = "DEEPLOY_NODE_OPERATIONS"
# The coordinator issues 110-second challenges. Allow a worker's clock to lag by up to 70 seconds.
REPAIR_MAX_FUTURE_SECONDS = 180
REPAIR_INSPECTION_INTERVAL = 5
# Seconds a report write waits for peer confirmation before the next pass retries it.
PUBLISH_TIMEOUT = 15
TERMINAL_REPORT_STATES = ("stopped", "failed")
# Pace repairs closely at first, then slowly while a coordinator still owes its receipt.
SOURCE_REPLAY_LIMIT = 3
SOURCE_REPLAY_INTERVAL = 30
SOURCE_COORDINATOR_REPLAY_INTERVAL = 300
# Shared by lifecycle objects in this interpreter; recreating a journal reader
# is not evidence that the process owning native plugin threads has exited.
PROCESS_ID = uuid.uuid4().hex
ERRORS = {
  "PLUGIN_LOAD_FAILED": "Plugin code could not be loaded.",
  "PLUGIN_INIT_FAILED": "Plugin initialization failed.",
  "PLUGIN_EXECUTION_FAILED": "Plugin execution failed.",
  "PLUGIN_STOP_FAILED": "Workload shutdown could not be confirmed.",
  "CONFIGURATION_REJECTED": "Pipeline configuration was rejected.",
  "WORKLOAD_START_FAILED": "Workload startup failed.",
  "WORKLOAD_UNHEALTHY": "Workload readiness check failed.",
  "SOURCE_UNREACHABLE": "The configured source could not be reached.",
  "IMAGE_PULL_FAILED": "Container image could not be downloaded.",
  "SECRET_RESOLUTION_FAILED": "Protected configuration could not be resolved.",
}
# The failures that a later start of the workload can clear (a start, an image fetch). An instance leaves one of
# them once its plugin no longer holds the error code (the runner reported a new status after the failure) and is
# ready, or when a node restart starts the attempt again; before, every failure was kept for the attempt although
# the app ran again. Every other code is still kept for the attempt.
RECOVERABLE_ERRORS = ("WORKLOAD_START_FAILED", "IMAGE_PULL_FAILED")


def stateless_worker_identities(config, *, force_edit=False):
  """Read the stable component IDs accepted for replacement.

  Application state is attested separately by the signed wallet request. The
  runtime accepts local mounts only for a Force edit command and excludes
  synchronization and one-time commands from either replacement path.

  Parameters
  ----------
  config : dict
    The complete deployed or requested pipeline.
  force_edit : bool, optional
    Permit local storage declarations under the dedicated worker command.

  Returns
  -------
  frozenset
    Nonempty set of distinct plugin signature and instance ID pairs.

  Examples
  --------
  >>> stateless_worker_identities({"PLUGINS": []})
  Traceback (most recent call last):
  ...
  ValueError: Replacement requires plugins with stable signatures and instance IDs.
  """
  instances = []
  local_mounts = ("VOLUMES", "FILE_VOLUMES", "FIXED_SIZE_VOLUMES")
  if config.get("PIPELINE_COMMAND"):
    raise ValueError("Replacement cannot replay a pipeline command.")
  for group in config.get("PLUGINS") or []:
    signature = group.get("SIGNATURE")
    # Preserve the plugin's runtime identity while leaving plugin selection to normal deployment validation.
    if not isinstance(signature, str) or not signature.strip() or not group.get("INSTANCES"):
      raise ValueError("Replacement requires plugins with stable signatures and instance IDs.")
    for instance in group["INSTANCES"]:
      sync = instance.get("SYNC")
      if (instance.get("INSTANCE_COMMAND")
          or (not force_edit and any(instance.get(key) for key in local_mounts))
          or not isinstance(sync or {}, dict)
          or (sync or {}).get("ENABLED", False) is not False
          or (force_edit and sync is not None and (not isinstance(sync, dict) or sync.get("enabled", False) is not False))):
        raise ValueError("Replacement cannot use local mounts, synchronization or one-time commands.")
      if force_edit:
        volumes = instance.get("FIXED_SIZE_VOLUMES")
        if volumes is not None and (not isinstance(volumes, dict) or any(
            not isinstance(volume, dict) or volume.get("FORCE_RECREATE", False) is not False for volume in volumes.values()
        )):
          raise ValueError("Force edit cannot recreate or apply malformed fixed-size volumes.")
      for field, overrides in instance.items():
        if field.upper() not in ("PER_NODE_CONFIG", "PERNODECONFIG") or not overrides:
          continue
        # Historical configs let the runner apply default and per-target settings after admission.
        if not isinstance(overrides, dict):
          raise ValueError("Replacement requires a valid per-worker configuration.")
        candidates = [overrides]  # Keep rejecting mount keys written directly on a malformed overlay.
        for selector, values in overrides.items():
          # Bare selectors are the historical by-node form. Structured selector maps add one level.
          if isinstance(values, dict) and selector in ("byIndex", "BY_INDEX", "byNode", "BY_NODE"):
            candidates.extend(values.values())
          else:
            candidates.append(values)
        for overlay in candidates:
          if not isinstance(overlay, dict):
            if force_edit:
              raise ValueError("Replacement requires a valid per-worker configuration.")
            continue  # Keep the released stateless overlay interpretation.
          for key, value in overlay.items():
            field_name = key.upper()
            if force_edit and field_name == "SYNC" and (
                not isinstance(value, dict) or any(value.get(flag, False) is not False for flag in ("ENABLED", "enabled"))):
              raise ValueError("Replacement cannot use per-worker synchronization.")
            if value and field_name in (("INSTANCE_COMMAND",) if force_edit else local_mounts):
              raise ValueError("Replacement cannot use these per-worker overrides.")
      instance_id = instance.get("INSTANCE_ID")
      if not isinstance(instance_id, str) or not instance_id:
        raise ValueError("Replacement requires plugins with stable signatures and instance IDs.")
      instances.append((signature, instance_id))  # Preserve the runtime identity even across config edits.
  if not instances or len(set(instances)) != len(instances):
    raise ValueError("Replacement requires plugins with stable signatures and instance IDs.")
  return frozenset(instances)



def repair_config_fingerprint(config):
  """Fingerprint the private canonical configuration checked by both repair participants.

  Object keys are ordered for serialization. All configured values and array
  positions survive, apart from worker transport and reporting metadata.

  Parameters
  ----------
  config : dict
      Legacy canonical worker configuration.

  Returns
  -------
  str
      Local-only SHA-256 hex. Encrypt for the intended worker before transport.

  Examples
  --------
  >>> repair_config_fingerprint({"PLUGINS": []}) == repair_config_fingerprint({"TIME": 42, "PLUGINS": []})
  True
  """
  canonical = deepcopy(config)  # Normalization must never alter the worker or future deployment.
  for field in ("TIME", "SESSION_ID", "LAST_UPDATE_TIME", "plugins", "INITIATOR_ID", "INITIATOR_ADDR",
                "MODIFIED_BY_ID", "MODIFIED_BY_ADDR", "VALIDATED"):
    canonical.pop(field, None)  # These fields are stamped by the worker or transport.
  if canonical.get(OPERATION_KEY) is None:
    canonical.pop(OPERATION_KEY, None)  # Preserve any non-null metadata, including empty containers.
  for plugin in canonical["PLUGINS"]:
    for instance in plugin["INSTANCES"]:
      instance.pop("CHAINSTORE_RESPONSE_KEY", None)  # This callback key is generated per command.
      if instance.get("DEEPLOY_RUNTIME_ARTIFACTS") is None:
        instance.pop("DEEPLOY_RUNTIME_ARTIFACTS", None)  # Populated artifact records remain significant.
  encoded = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
  return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _matches_repair_fingerprint(config, expected):
  """Check a local pipeline against the decrypted repair fingerprint.

  Parameters
  ----------
  config : dict
      Current local pipeline.
  expected : str
      Validated configuration digest from the scoped coordinator command.

  Returns
  -------
  bool
      Whether the local pipeline can be encoded and matches the digest.

  Examples
  --------
  >>> _matches_repair_fingerprint({}, "a" * 64)
  False
  """
  try:
    return hmac.compare_digest(expected, repair_config_fingerprint(config))
  except (TypeError, ValueError, KeyError, AttributeError):
    return False  # A stream can become incomplete during configuration replacement.


# Only these runner errors can be superseded by evidence of a later source start.
SOURCE_FAILURES = {"WORKLOAD_START_FAILED", "WORKLOAD_UNHEALTHY", "IMAGE_PULL_FAILED", "SOURCE_UNREACHABLE"}


def deployment_source_mode(signature, pipeline, instance):
  """Determine how a runner selects the version to start.

  A persisted pipeline carries the same job type and instance fields as a new deployment.

  Parameters
  ----------
  signature : str
      Plugin signature from the canonical pipeline.
  pipeline : dict
      Pipeline containing the deployment specifications.
  instance : dict
      Configuration of this particular instance.

  Returns
  -------
  str or None
      The source mode, or None for a plugin outside the source policy.

  Examples
  --------
  >>> deployment_source_mode("WORKER_APP_RUNNER", {}, {})
  'following'
  """
  signature = signature.upper()
  if signature not in ("WORKER_APP_RUNNER", "CONTAINER_APP_RUNNER"):
    return None
  specs = pipeline.get("DEEPLOY_SPECS")
  if isinstance(specs, dict):
    secret_revision = specs.get("secret_revision")
    # Repair restores the commit from this host's signed stop, which can differ across hosts.
    if (signature == "WORKER_APP_RUNNER" and isinstance(secret_revision, str)
        and secret_revision.endswith(":repair_v1:restore")):
      return None
    if specs.get("job_app_type") == "service":
      return "service"
  return "pinned" if instance.get("PINNED_VERSION") is True else "following"


class DeploymentLifecycle:
  """Track operation attempts independently of plugin execution threads.

  Load and persist worker observations and publish signed deployment reports.
  A report can outlive the thread that ran its workload.

  Parameters
  ----------
  path : str or os.PathLike
      Private local journal path. Unreadable/corrupt journals fail closed.
  node_addr : str
      Blockchain address used for signed observations.
  source_modes : bool, optional
      Whether the installed edge runtime supports following and pinned runners.

  Returns
  -------
  DeploymentLifecycle
      A journal and its in-memory observer and publisher state.

  Raises
  ------
  ValueError
      The primary journal is invalid JSON or its root is not a mapping.
  OSError
      Reading, synchronizing or migrating the primary journal failed.

  Examples
  --------
  >>> DeploymentLifecycle("/var/cache/node/operations.json", node_addr)  # doctest: +SKIP

  Notes
  -----
  Coordinator delivery receipts live beside the primary journal so older
  publishers can read and sign the ordinary attempt records.
  """

  def __init__(self, path, node_addr, source_modes=False):
    """
    Load the node's deployment journal and reset the observations a restart makes stale.

    Read the private journal when it exists. Restartable observations return
    to "starting". Instances that still report return to "initializing".
    A confirmed bound instance keeps its last observation. Inspection reports,
    stopping and stopped attempts, and failures outside the recovery rules
    retain their persisted status.

    Parameters
    ----------
    path : str or os.PathLike
      Private local journal path. Unreadable/corrupt journals fail closed.
    node_addr : str
      Blockchain address used for signed observations.
    source_modes : bool, optional
      Track source-following workloads when enabled for deployment pipelines.

    Returns
    -------
    None
      The journal records and empty runtime maps are set on the new object.

    Raises
    ------
    ValueError
      If the journal does not hold a mapping of records.
    json.JSONDecodeError
      If the journal is not valid JSON.
    OSError
      If the primary journal cannot be read, synchronized or migrated.

    Examples
    --------
    >>> lifecycle = DeploymentLifecycle(os.path.join(data_folder, "deeploy_node_operations.json"), node_addr)
    >>> lifecycle.records["operation|deploy"]["status"]  # persisted "failed" with WORKLOAD_START_FAILED
    'starting'

    Notes
    -----
    A non-aborted failed attempt recovers only if it has failed instances and
    every failed instance has a recoverable error. Missing readiness proof
    allows an active attempt to report again. An unchanged terminal receipt
    suppresses replay only for the matching persisted report.
    """
    self.path = path
    self.node_addr = node_addr
    self.source_modes = source_modes
    self.process_id = PROCESS_ID
    self.lock = threading.RLock()
    # Shutdown waits for live plugin observation, independently of journal I/O and orphan cleanup.
    self._observation_lock = threading.Lock()
    self.records = {}
    # Keep delivery receipts outside the record mapping that previous runtimes sign.
    self._delivery_path = os.fspath(path) + ".deliveries"
    # Start without proof so a missing file leaves eligible reports pending.
    self._delivery_receipts = {}
    self._replacement_revisions = {}  # Durable minimum revision after replacement, indexed by job and pipeline.
    self._legacy_repair_aborts = {}  # Index only versioned conditional retirements for fast legacy startup checks.
    self.plugins = {}
    self._published = {}
    # Attempt key -> (snapshot, final) of the last report write a chain store refused: the snapshot is reported
    # once, and one refused for a reason no higher sequence can clear (final) is not written again while it is
    # unchanged. Before, such a snapshot was bumped, saved, signed and refused again at every pass, once a second.
    self._refused = {}
    # The log method start() receives; publish() reports a refused snapshot through it.
    self._report = None
    self._volume_capacity_samples = {}  # Latest short-lived storage measurement per retired attempt, outside the signed journal.
    self._last_repair_inspection_by_job = {}  # A slow inspection only throttles another probe of the same job.
    # Keep the latest signed report and its outstanding recipients for active readiness and source updates.
    self._source_delivery = {}
    self._peer_sessions = {}
    self._peer_session = None
    self._confirmed_peers = None
    self._stop = threading.Event()
    self._thread = None
    self._cleanup = None
    if os.path.exists(path):
      with open(path, encoding="utf-8") as stream:
        self.records = json.load(stream)
      if not isinstance(self.records, dict):
        raise ValueError("Invalid deployment lifecycle journal")
      # A process can restart after rename but before the directory sync was acknowledged.
      self._sync_journal_directory()
      # Checkpoints are optional proof. Missing or unreadable proof leaves delivery pending.
      self._load_delivery_receipts()
      # Remove prior embedded fields before an older writer can sign them.
      self._migrate_embedded_receipts()
      # A persisted readiness observation is not evidence after node restart.
      for key, record in self.records.items():
        if (record.get("active") and not record["aborted"] and record.get("ready_reported")
            and not self._has_ready_delivery(key, record)):
          # An older journal's quorum flag does not say whether its coordinator received readiness.
          record.pop("ready_reported", None)
        if record.get("stateless_replacement") is True:
          self._index_stateless_replacement(record)  # Reestablish the fence before loading recovered configs.
        if (record.get("parent_operation_id") or record.get("confirm_prior_stop") is True) and "job_id" in record:
          self._legacy_repair_aborts.setdefault(record["app_id"], set()).add((str(record["job_id"]), 0))
        # Retry a failed start after process restart only when every failed instance can recover.
        failures = [(instance.get("error") or {}).get("code") for instance in record["instances"]
                    if instance["status"] == "failed"]
        # Preserve inspection evidence and terminal stop status in the journal.
        if record["attempt"] != "inspect" and record["status"] not in ("stopping", "stopped") and (
          record["status"] != "failed" or (
            not record["aborted"] and failures and all(code in RECOVERABLE_ERRORS for code in failures)
          )
        ):
          # A restarted workload needs fresh readiness evidence for instances that still report.
          record["status"] = "starting"
          for instance in record["instances"]:
            # A confirmed bound instance retains its final observation in a mixed pipeline.
            if not record.get("ready_reported") or instance.get("source_mode") == "following":
              instance.update(status="initializing", error=None)
        # Compute a terminal digest only for entries that have a receipt to validate.
        terminal = self._delivery_receipts.get(key, {}).get("terminal")
        if (terminal and record["status"] in TERMINAL_REPORT_STATES
            and terminal == self._delivery_checkpoint(record, "terminal")):
          # Only an unchanged, coordinator-confirmed terminal receipt survives as already published.
          self._published[key] = deepcopy(self._report_fingerprint(record))

  def _save(self, records=None):
    """Persist a journal snapshot atomically and acknowledge its durability.

    Write the primary journal in its existing record layout.

    Parameters
    ----------
    records : dict or None
      Staged snapshot, or the current journal when omitted.

    Returns
    -------
    None
      The snapshot file and its directory entry have been synchronized.

    Raises
    ------
    OSError
      Creating, writing, replacing or syncing the snapshot failed.
    TypeError or ValueError
      The snapshot could not be encoded as JSON.

    Examples
    --------
    >>> service._save(staged_records)  # doctest: +SKIP

    Notes
    -----
    A staged snapshot does not change the in-memory record mapping. Directory
    synchronization can fail after replacement has made the new file visible.
    """
    # The primary journal keeps its existing record layout for older writers.
    self._save_json(self.path, self.records if records is None else records)

  def _save_json(self, path, snapshot):
    """Atomically write a protected file alongside the worker journal.

    The journal and its receipt file share a directory and a durability barrier.

    Parameters
    ----------
    path : str or os.PathLike
      Journal or receipt path in the private journal directory.
    snapshot : dict
      Complete replacement contents.

    Returns
    -------
    None

    Raises
    ------
    OSError
      Opening, writing, replacing, syncing or removing a file failed.
    TypeError or ValueError
      The snapshot could not be encoded as JSON.

    Examples
    --------
    >>> journal._save_json(journal.path, journal.records)  # doctest: +SKIP

    Notes
    -----
    Each destination is replaced atomically by itself. A successful return
    also requires the file and its parent directory to be synced.
    """
    # Write the complete snapshot to a private temporary file before replacing anything.
    folder = os.path.dirname(self.path)
    # The first journal write may need to create its private directory.
    os.makedirs(folder, exist_ok=True)
    # Keep the temporary file on the destination filesystem for atomic replacement.
    fd, temporary = tempfile.mkstemp(prefix=".deeploy-", dir=folder)
    try:
      with os.fdopen(fd, "w", encoding="utf-8") as stream:
        # Encode the entire snapshot with stable key ordering before exposing it.
        json.dump(snapshot, stream, sort_keys=True)
        # Transfer buffered text to the file descriptor before syncing it.
        stream.flush()
        # Persist the new file contents before replacing the destination.
        os.fsync(stream.fileno())
      # Replace the target only after the entire new file is durable.
      os.replace(temporary, path)
      # Persist the replacement directory entry as a separate durability step.
      self._sync_journal_directory()
    finally:
      if os.path.exists(temporary):
        # Remove the staging file if a failed replacement left it behind.
        os.unlink(temporary)

  def _load_delivery_receipts(self):
    """Load optional coordinator delivery proofs from the separate file.

    An unusable receipt file leaves the authoritative journal readable and
    allows a potentially unconfirmed report to be delivered again.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> journal._load_delivery_receipts()  # doctest: +SKIP

    Notes
    -----
    An unreadable file or invalid JSON leaves optional proof unavailable.
    Each receipt is validated against the primary journal before use.
    """
    try:
      with open(self._delivery_path, encoding="utf-8") as stream:
        # Parse only local state, leaving the primary journal independent of this read.
        receipts = json.load(stream)
    except (OSError, ValueError):
      return
    if isinstance(receipts, dict):
      # Ignore malformed entries rather than using them as evidence of delivery.
      self._delivery_receipts = {key: item for key, item in receipts.items() if isinstance(item, dict)}

  def _migrate_embedded_receipts(self):
    """Remove private receipt fields written by earlier candidate builds.

    Rewrite the legacy-visible journal before saving valid receipts separately.
    Interruption may require one new delivery of a report.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Raises
    ------
    OSError
      Rewriting the journal or saving a migrated receipt failed.
    TypeError or ValueError
      The journal snapshot or receipt data could not be encoded as JSON.

    Examples
    --------
    >>> journal._migrate_embedded_receipts()  # doctest: +SKIP

    Notes
    -----
    During migration the old-format journal is made safe to sign before a
    separate receipt file is updated. Interruption between writes can leave
    the report without proof and eligible for re-delivery.
    """
    # Preserve all existing receipts and authoritative journal fields.
    receipts = self._delivery_receipts.copy()
    # Avoid rewriting a journal that never contained embedded proof.
    rewritten = False
    for key, record in self.records.items():
      if "ready_coordinator_confirmed" not in record and "terminal_report_digest" not in record:
        continue
      # Remove these fields from every legacy-visible record before another runtime can sign it.
      ready = record.pop("ready_coordinator_confirmed", None)
      # Extract the terminal digest separately for comparison with the current record.
      terminal = record.pop("terminal_report_digest", None)
      # Even an invalid old receipt requires the authoritative file to be rewritten.
      rewritten = True
      # The earlier candidate stored this proof only after marking the ready record delivered.
      entry = receipts.get(key, {}).copy()
      if ready is True and record.get("ready_reported") is True:
        # Bind the old readiness proof to this admitted attempt.
        entry["ready"] = self._delivery_checkpoint(record, "ready")
      if record["status"] in TERMINAL_REPORT_STATES and terminal == self._delivery_digest(self._report_fingerprint(record)):
        # Import only a terminal digest that describes the record still held by the journal.
        entry["terminal"] = self._delivery_checkpoint(record, "terminal")
      if entry:
        # Retain either migrated or previously saved proof under the same journal key.
        receipts[key] = entry
    if rewritten:
      # Preserve the exact record contents other than the two implementation-private fields.
      self._save()
      if receipts != self._delivery_receipts:
        # A lost sidecar update leaves an unproven record eligible for delivery.
        self._save_json(self._delivery_path, receipts)
        # Expose receipts in memory only after the sidecar update succeeds.
        self._delivery_receipts = receipts

  def _sync_journal_directory(self):
    """Confirm durability of the directory entry for the journal.

    Sync the containing directory after a file replacement or when resuming
    a process that may have stopped before acknowledging that sync.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Raises
    ------
    OSError
      Opening, synchronizing or closing the directory failed.

    Examples
    --------
    >>> service._sync_journal_directory()  # doctest: +SKIP

    Notes
    -----
    The directory descriptor is closed even when synchronization fails.
    """
    directory = os.open(os.path.dirname(self.path), os.O_RDONLY)
    try:
      os.fsync(directory)
    finally:
      os.close(directory)

  @staticmethod
  def key(operation):
    """Return the identity of one deployment or restoration attempt."""
    return operation["operation_id"] + "|" + operation["attempt"]

  def admit(self, config, sender, validated, rejected=False, repair_evidence=None, *, retry_retirement=False,
            unseen_abort=False, predecessor_key=None, stopped_retirement=None):
    """Persist a command before configuration mutation or plugin construction.

    Parameters
    ----------
    config : dict
        Canonical pipeline configuration or scoped stop envelope.
    sender : str
        Authenticated transport sender, never a user-supplied owner field.
    validated : bool
        Transport authorization result.
    rejected : bool, optional
      Record a failed admission while retaining any previously active workload.
    repair_evidence : dict, optional
      Worker-verified evidence for a conditional retirement.
    retry_retirement : bool, optional
      Rebuild a rejected inactive retirement after its predecessor was revalidated.
    unseen_abort : bool, optional
      The scoped stop handler checked the absence of local config and runtime bindings under the lock.
    predecessor_key : str, optional
      A blank legacy row whose signed predecessor and current local state have been matched under the lock.
    stopped_retirement : dict, optional
      The completed local retirement verified by ``retire`` with the admission lock held.

    Returns
    -------
    bool
        Whether the command may be applied. Aborted starts return False.

    Examples
    --------
    >>> lifecycle.admit(config, authenticated_sender, True)  # doctest: +SKIP
    True
    """
    operation = config[OPERATION_KEY]
    if not isinstance(operation, dict):
      raise ValueError("Invalid deployment operation")
    if not validated or operation.get("coordinator") != sender:
      raise ValueError("Deployment coordinator does not match authenticated sender")
    if operation.get("attempt") not in ("deploy", "restore", "retire"):
      raise ValueError("Invalid deployment attempt")
    repair_start = operation.get("action") == "start_repaired_worker_v1"
    replacement_start = operation.get("action") in REPLACEMENT_STARTS
    force_edit = operation.get("action") == FORCE_EDIT_START
    if repair_start or replacement_start:
      operation = dict(operation, action="start")  # Give a verified repair the regular tracked runtime lifecycle.
    if operation.get("action") not in ("start", "stop", "retire"):
      raise ValueError("Invalid deployment action")
    if (operation["action"] == "retire") != (operation["attempt"] == "retire"):
      raise ValueError("Retirement requires its own action and attempt")
    if not isinstance(operation.get("operation_id"), str) or not operation["operation_id"] or "|" in operation["operation_id"]:
      raise ValueError("Invalid deployment identity")
    if not isinstance(operation.get("revision"), int) or isinstance(operation["revision"], bool):
      raise ValueError("Invalid deployment revision")
    if not isinstance(operation.get("peers"), list) or any(not isinstance(peer, str) or not peer for peer in operation["peers"]):
      raise ValueError("Invalid deployment reporting peers")
    key = self.key(operation)
    with self.lock:
      current = self.records.get(key)
      specs = config.get("DEEPLOY_SPECS") or {}
      identity = (config["NAME"], str(specs.get("job_id")))
      replacement_floor = self._replacement_revisions.get(identity, 0)
      if operation["action"] == "start" and operation["revision"] < replacement_floor:
        # A newer update may restore older saved content after its own rollout stops.
        deploy = self.records.get(operation["operation_id"] + "|deploy") or {}
        if not (operation["attempt"] == "restore" and deploy.get("revision", 0) > replacement_floor
                and deploy.get("coordinator") == sender and deploy.get("app_id") == config["NAME"]
                and str(deploy.get("job_id")) == identity[1] and deploy.get("aborted") and deploy.get("status") == "stopped"
                and (deploy.get("instances") or deploy.get("stop_disposition") == NEVER_STARTED)):
          return False  # A delayed start or restore from before replacement cannot revive a displaced revision.
      if replacement_start:
        if (operation["attempt"] != "deploy" or type(operation.get("job_id")) is not int
            or str(operation["job_id"]) != identity[1] or specs.get("revision") != operation["revision"]
            or not isinstance(config.get("OWNER"), str) or not config["OWNER"]
            or specs.get("secret_revision") != operation["operation_id"] + ":deploy"):
          return False
        stateless_worker_identities(config, force_edit=force_edit)  # Validate before displacing the previous attempt.
      if current and operation["action"] == "start" and current.get("force_edit", False) != force_edit:
        return False  # A retry cannot change the approved mode of a journaled attempt.
      if repair_start:
        parent = operation.get("parent_operation_id")
        job_id = operation.get("job_id")
        specs = config.get("DEEPLOY_SPECS") or {}
        if (not isinstance(parent, str) or not parent or "|" in parent or parent == operation["operation_id"]
            or type(job_id) is not int or str(specs.get("job_id")) != str(job_id)
            or (current and (current.get("parent_operation_id") != parent or current.get("job_id") != job_id))
            or specs.get("revision") != operation["revision"]
            or specs.get("secret_revision") != operation["operation_id"] + ":repair_v1:" + operation["attempt"]):
          return False  # Unversioned or differently scoped credentials cannot start a repaired workload.
        proof = self.records.get(operation["operation_id"] + "|retire") or self.records.get(parent + "|retire") or {}
        instances = [(p["SIGNATURE"], i["INSTANCE_ID"]) for p in config.get("PLUGINS", []) for i in p["INSTANCES"]]
        if (len(instances) != 1 or instances[0][0] != "WORKER_APP_RUNNER"
            or self._repair_stop_commit(proof, config["NAME"], job_id, instances[0][1], parent, sender) is None):
          return False  # Require this worker's own matching prior stop on either side of the repair.
      if current and (current["coordinator"] != sender or current["app_id"] != config["NAME"] or current["revision"] != operation["revision"]):
        raise ValueError("Deployment attempt identity conflict")
      if (current and current.get("job_id") not in (None, "") and operation.get("job_id") is not None
          and str(current["job_id"]) != str(operation["job_id"])):
        return False  # A command for a different job cannot change an attempt with the same operation ID.
      if current and operation["action"] == "start" and (current["aborted"] or not current.get("active", False)):
        return False
      # Stage this attempt and affected active flags. Other journal entries keep their object identity.
      staged = self.records.copy()
      # A rejected retirement owns no runtime. Rebuild its observations only after retire() revalidates the occupant.
      if current is None or (retry_retirement and operation["action"] == "retire" and not rejected
                             and not current.get("active") and (current.get("error") or {}).get("code") == "CONFIGURATION_REJECTED"):
        previous_sequence = current["sequence"] if current is not None else 0
        other_active = any(record.get("active", False) and record["app_id"] == config["NAME"] for record in self.records.values())
        if operation["action"] in ("start", "retire") and not rejected:
          for record_key, record in self.records.items():
            if record["app_id"] == config["NAME"] and record.get("active"):
              staged[record_key] = dict(record, active=False)
        instances = []
        for group in config.get("PLUGINS", []):
          for item in group.get("INSTANCES", []):
            observation = dict(signature=group["SIGNATURE"], instance_id=item["INSTANCE_ID"], status="initializing",
                               error=None, possibly_started=operation["action"] == "retire")
            if self.source_modes:
              mode = deployment_source_mode(group["SIGNATURE"], config, item)
              if mode:
                observation["source_mode"] = mode  # A readiness deadline can expire before construction.
            instances.append(observation)
        current = {
          "operation_id": operation["operation_id"], "attempt": operation["attempt"],
          "revision": operation["revision"], "coordinator": sender,
          "node_addr": self.node_addr, "app_id": config["NAME"],
          "status": "accepted", "instances": instances, "sequence": previous_sequence,
          "updated_at": time.time(), "aborted": False,
          "active": not rejected and (operation["action"] in ("start", "retire") or not other_active),
          "peers": list(dict.fromkeys(operation["peers"] + [sender])),
        }
        if repair_evidence is not None:
          # Fsync scoped proof and Git binding in the same journal write as the abort, including after a crash.
          current.update({field: repair_evidence[field] for field in (
            "parent_operation_id", "challenge", "order_digest", "config_seal_hash", "job_id",
          )})
          current["instances"][0]["runtime_artifacts"] = {"git_commit": repair_evidence["git_commit"]}
        if operation.get("job_id") is not None:
          current["job_id"] = operation["job_id"]  # Bind tracked local occupancy even after its config is removed.
        if replacement_start:
          current["stateless_replacement"] = True
          if force_edit:
            current["force_edit"] = True  # Keep the newer action bound to this attempt across restart.
        if repair_start:
          current.update(parent_operation_id=parent, job_id=job_id)  # The already-stopped worker also fences legacy replay.
        if unseen_abort:
          # A job-scoped STOP won admission before any config or runtime binding existed for this attempt.
          current.update(active=False, stop_disposition=NEVER_STARTED, status="stopped")
        if stopped_retirement is not None:
          # Save the new receipt and transfer ownership in the same journal write.
          fields = ("signature", "instance_id", "status", "possibly_started", "process_id", "process_bound",
                    "source_mode", "runtime_artifacts")
          current.update(status="stopped", retired_operation_id=operation["expected_previous_operation_id"],
                         instances=[{field: deepcopy(prior[field]) for field in fields if field in prior}
                                    for prior in stopped_retirement["instances"]])
      else:
        current = current.copy()  # The transition below only changes top-level fields.
      staged[key] = current
      if operation["action"] in ("stop", "retire") and not rejected:
        current["aborted"] = True
        if current["status"] != "stopped":
          current["status"] = "stopping"
      if rejected:
        current["status"] = "failed"
        current["error"] = {"code": "CONFIGURATION_REJECTED", "message": ERRORS["CONFIGURATION_REJECTED"]}
      if predecessor_key is not None:
        # Backfill the displaced row in the same commit that fences it and admits the replacement.
        staged[predecessor_key] = dict(staged[predecessor_key], job_id=operation["job_id"])
        current["legacy_predecessor_key"] = predecessor_key  # A retry can finish an interrupted config write.
      self._save(staged)  # A failed write must leave cleanup and publication on the old snapshot.
      self.records = staged
      if repair_evidence is not None or repair_start:
        # Preserve the tombstone when a tracked deployment takes over, including before its config-file write.
        self._legacy_repair_aborts.setdefault(current["app_id"], set()).add((str(current["job_id"]), 0))
      if replacement_start:
        self._index_stateless_replacement(current)  # Do not fence anything until the journal write is confirmed.
    return True

  def _index_stateless_replacement(self, record):
    """Index the minimum tracked revision and the legacy fence for a durable replacement.

    Parameters
    ----------
    record : dict
      Persisted journal entry for the signed replacement.

    Returns
    -------
    None
      Updates the in-memory indexes.

    Examples
    --------
    >>> service._index_stateless_replacement(entry)  # doctest: +SKIP
    """
    app_id, job_id = record["app_id"], str(record["job_id"])
    identity = (app_id, job_id)
    self._replacement_revisions[identity] = max(record["revision"], self._replacement_revisions.get(identity, 0))
    self._legacy_repair_aborts.setdefault(app_id, set()).add((job_id, 0))

  def legacy_replacement_row(self, name):
    """Find the only active legacy deployment eligible for a historical binding.

    Parameters
    ----------
    name : str
      Pipeline name, read while holding admission.

    Returns
    -------
    dict or None
      Local identity snapshot for out-of-lock verification.

    Examples
    --------
    >>> lifecycle.legacy_replacement_row("worker")  # doctest: +SKIP
    """
    occupants = [row for row in self.records.values() if row.get("active") and row.get("app_id") == name]
    if len(occupants) != 1:
      return None  # Multiple active records make ownership ambiguous, even if one row has a known job.
    row = occupants[0]
    if (row.get("job_id") in (None, "") and row.get("attempt") == "deploy" and row.get("aborted") is False
        and row.get("status") != "stopped" and type(row.get("revision")) is int and row["revision"] >= 0):
      # Observation status can change during verification. Admission rechecks identity and components independently.
      return {field: row[field] for field in ("operation_id", "attempt", "revision", "coordinator", "node_addr", "app_id")}
    return None

  def can_replace_stateless_worker(self, incoming, previous, predecessor=None):
    """Check local ownership and identity before applying a complete replacement.

    Parameters
    ----------
    incoming, previous : dict
      Requested pipeline and its local occupant, if one exists.
    predecessor : tuple, optional
      Worker-verified legacy row identity and signed component identities.

    Returns
    -------
    bool
      Whether the replacement may use this local pipeline name.

    Examples
    --------
    >>> service.can_replace_stateless_worker(replacement, occupant)  # doctest: +SKIP
    True
    """
    operation = incoming[OPERATION_KEY]
    force_edit = operation.get("action") == FORCE_EDIT_START  # A tracked legacy start never grants local-data consent.
    job_id = str(operation.get("job_id"))
    specs = previous.get("DEEPLOY_SPECS") or {}
    tracked = previous.get(OPERATION_KEY)
    admitted = self.records.get(self.key(operation), {})
    if admitted.get("stateless_replacement"):
      # The operation ID is immutable. A resend cannot introduce a component missing from the admission journal.
      accepted = {(item["signature"], item["instance_id"]) for item in admitted["instances"]}
      if admitted.get("force_edit", False) != force_edit or stateless_worker_identities(incoming, force_edit=force_edit) != accepted:
        return False
    legacy = self.legacy_replacement_row(incoming["NAME"])
    if legacy is not None:
      if predecessor is None or predecessor[0] != legacy or legacy["revision"] >= operation["revision"]:
        return False  # A still-active blank row needs verified ownership and strictly newer input.
      row = self.records[self.key(legacy)]
      instances = [(item["signature"], item["instance_id"]) for item in row["instances"]]
      if len(instances) != len(predecessor[1]) or frozenset(instances) != predecessor[1] or (
          stateless_worker_identities(incoming, force_edit=force_edit) != predecessor[1]):
        return False  # Require agreement between signed placement, local journal and requested components.
      if not previous:
        return True
      return self._matches_legacy_occupant(incoming, previous, legacy, predecessor[1], force_edit=force_edit)
    if predecessor is not None:
      return False  # Ownership changed while the worker was checking remote evidence.
    # Journal state also owns the name when the canonical config is newer, unavailable or already removed.
    for record in self.records.values():
      if not record.get("active") or record["app_id"] != incoming["NAME"]:
        continue
      if record["revision"] >= operation["revision"] and self.key(record) != self.key(operation):
        return False  # A conflicting active record orders starts even when its job is unknown or stopped.
      if str(record.get("job_id")) != job_id:
        if record.get("status") != "stopped" or previous:
          return False  # Several active rows cannot silently account for a new job or a blank predecessor.
    if not previous:
      return True
    if admitted.get("stateless_replacement") and admitted.get("legacy_predecessor_key"):
      # The previous config file can still be present after both journal transitions were committed.
      displaced = self.records.get(admitted["legacy_predecessor_key"], {})
      if (not displaced.get("active") and str(displaced.get("job_id")) == job_id
          and self._matches_legacy_occupant(incoming, previous, displaced, accepted, force_edit=force_edit)):
        return True
    if (str(specs.get("job_id")) != job_id
        or str(previous.get("OWNER", "")).lower() != str(incoming.get("OWNER", "")).lower()):
      return False  # An occupied pipeline name must still identify this job and its owner.
    if tracked and self.key(tracked) == self.key(operation):
      return True  # Retry after the journal was committed.
    if type(specs.get("revision", 0)) is not int or specs.get("revision", 0) >= operation["revision"]:
      return False  # A delayed replacement must not overwrite a newer tracked deployment.
    try:
      # BusinessManager restarts a matching plugin under the new attempt only after its old instance stops locally.
      return stateless_worker_identities(incoming, force_edit=force_edit) == stateless_worker_identities(previous, force_edit=force_edit)
    except ValueError:
      return False

  @staticmethod
  def _matches_legacy_occupant(incoming, previous, row, components, *, force_edit=False):
    """Check a surviving configuration against the exact tracked predecessor.

    Parameters
    ----------
    incoming, previous, row : dict
      Proposed pipeline, existing canonical config and verified legacy row.
    components : frozenset
      Verified component identities.
    force_edit : bool, optional
      Permit local storage in the verified occupant's configuration.

    Returns
    -------
    bool
      Whether any surviving config belongs to the same predecessor.

    Examples
    --------
    >>> DeploymentLifecycle._matches_legacy_occupant(incoming, previous, row, components)  # doctest: +SKIP
    True
    """
    tracked = previous.get(OPERATION_KEY) or {}
    specs = previous.get("DEEPLOY_SPECS") or {}
    job = str(incoming[OPERATION_KEY]["job_id"])
    spec_job, tracked_job = specs.get("job_id"), tracked.get("job_id")
    return ((spec_job in (None, "") or str(spec_job) == job) and (tracked_job in (None, "") or str(tracked_job) == job)
            and type(specs.get("revision")) is int and specs["revision"] == row["revision"]
            and type(tracked.get("revision")) is int and tracked["revision"] == row["revision"]
            and str(previous.get("OWNER", "")).lower() == str(incoming.get("OWNER", "")).lower()
            and all(tracked.get(field) == row[field] for field in ("operation_id", "attempt", "coordinator"))
            and stateless_worker_identities(previous, force_edit=force_edit) == components)

  def _has_attempt_binding(self, key, current, business):
    """Look for an exact local configuration or runtime attempt under admission.

    Parameters
    ----------
    key : str
      Operation and attempt key.
    current : dict
      Current canonical occupant of the pipeline name.
    business : object or None
      Worker BusinessManager, when initialized.

    Returns
    -------
    bool
      Whether a canonical stream or live runtime recognizes the attempt.

    Examples
    --------
    >>> lifecycle._has_attempt_binding("operation|deploy", {}, None)  # doctest: +SKIP
    False
    """
    tracked = current.get(OPERATION_KEY)
    if tracked and self.key(tracked) == key:
      return True  # A config can survive removal failure or be loaded after a restart.
    if any(attempt == key for attempt, _, _ in self.plugins):
      return True  # Attachment happens before construction, including while the plugin value is None.
    return business is not None and any(
      getattr(plugin, "_deployment_operation_key", None) == key for plugin in list(business.current_instances.values()))

  def admit_stop(self, config, sender, validated, current, business):
    """Fence a scoped STOP and classify a positively unseen deployment attempt.

    Parameters
    ----------
    config : dict
      Authenticated STOP envelope.
    sender : str
      Transport sender.
    validated : bool
      Transport authorization result.
    current : dict
      Current canonical occupant, read under the admission lock.
    business : object or None
      The worker's BusinessManager.

    Returns
    -------
    bool
      Whether the exact STOP may take effect.

    Examples
    --------
    >>> lifecycle.admit_stop(stop, sender, True, current, business)  # doctest: +SKIP
    True
    """
    operation = config[OPERATION_KEY]
    if operation.get("node_addr", self.node_addr) != self.node_addr:
      return False  # Reject a STOP explicitly scoped to a different worker.
    key = self.key(operation)
    tracked = current.get(OPERATION_KEY)
    if tracked and self.key(tracked) == key:
      current_job = tracked.get("job_id")
      if (tracked.get("revision") != operation.get("revision") or tracked.get("coordinator") != sender
          or (current_job not in (None, "") and operation.get("job_id") is not None
              and str(current_job) != str(operation["job_id"]))):
        return False  # A STOP for a conflicting revision or job cannot delete a surviving config.
    # An operation prefix belongs to the sender's key. Legacy STOPs continue ordinary shutdown without this disposition.
    scoped = (validated is True and isinstance(sender, str) and operation.get("coordinator") == sender
              and operation.get("attempt") == "deploy" and type(operation.get("job_id")) is int
              and operation["job_id"] > 0 and type(operation.get("revision")) is int and operation["revision"] >= 0
              and not config.get("PLUGINS") and isinstance(config["NAME"], str) and bool(config["NAME"])
              and re.fullmatch(hashlib.sha256(sender.encode()).hexdigest()[:16] + r"-[0-9a-f]{32}", operation["operation_id"]))
    with self.lock:
      unseen = bool(scoped and key not in self.records and not self._has_attempt_binding(key, current, business))
      return self.admit(config, sender, validated, unseen_abort=unseen)

  def recover_stateless_abort(self, name, operation, sender, current, business):
    """Attest a pristine historical v1 abort after authenticating the terminal dispatch.

    Parameters
    ----------
    name : str
      Exact app name from the verified terminal snapshot.
    operation : dict
      Query whose original terminal dispatch has been independently verified.
    sender : str
      Historical coordinator and authenticated transport sender.
    current : dict
      Current canonical occupant, read under the admission lock.
    business : object or None
      Current runtime instances when the manager has initialized.

    Returns
    -------
    bool
      Whether an existing row can supply the never-started receipt.

    Examples
    --------
    >>> lifecycle.recover_stateless_abort(name, query, sender, current, business)  # doctest: +SKIP
    True
    """
    key = self.key(operation)
    with self.lock:
      row = self.records.get(key)
      if (row is None or row.get("operation_id") != operation["operation_id"] or row.get("attempt") != "deploy"
          or row.get("app_id") != name or row.get("coordinator") != sender or row.get("node_addr") != self.node_addr
          or type(row.get("job_id")) is not int or row["job_id"] != operation["job_id"]
          or type(row.get("revision")) is not int or row["revision"] != operation["revision"]
          or row.get("active") is not False or row.get("aborted") is not True or row.get("instances") != []
          or self._has_attempt_binding(key, current, business)):
        return False
      if row.get("stop_disposition") == NEVER_STARTED and row.get("status") == "stopped":
        self._published.pop(key, None)  # Let a querying coordinator recover an exact receipt lost after delivery.
        return True
      pristine = {"operation_id", "attempt", "app_id", "node_addr", "coordinator", "job_id", "revision", "active",
                  "aborted", "instances", "sequence", "status", "updated_at", "peers"}
      if (set(row) != pristine or type(row["sequence"]) is not int or row["sequence"] != 0
          or key in self._published or self._delivery_receipts.get(key)
          or row["status"] != "stopping" or type(row["updated_at"]) not in (int, float)
          or not math.isfinite(row["updated_at"]) or not isinstance(row["peers"], list)
          or any(not isinstance(peer, str) or not peer for peer in row["peers"]) or sender not in row["peers"]):
        return False  # Exclude v1 admission, observation, repair, retirement copies and other journal formats.
      # Only the old v1 dispatch may explain this row: successful admission wrote its marker and nonempty instances first.
      # Its pristine private journal shape supplies local evidence independently of the coordinator's clock.
      staged = self.records.copy()
      staged[key] = dict(row, status="stopped", stop_disposition=NEVER_STARTED)
      self._save(staged)  # An interruption leaves either the original fenced row or the identical row with a receipt.
      self.records = staged
      return True

  def _repair_stop_commit(self, proof, name, job_id, instance_id, parent, sender):
    """Read the exact local STOP shared by repair preflight and tracked start.

    Parameters
    ----------
    proof : dict
        This worker's durable retirement record.
    name, instance_id, parent, sender : str
        Expected app, worker instance, prior operation and authenticated oracle.
    job_id : int
        Customer job in the signed command.

    Returns
    -------
    str or None
        The prior worker Git commit when every recorded scope matches.

    Examples
    --------
    >>> service._repair_stop_commit({}, "app", 31, "w", "parent", "oracle") is None
    True
    """
    items = proof.get("instances") or []
    # Older direct parent STOPs have no job ID. New conditional STOPs must name it explicitly.
    scope_matches = (type(proof["job_id"]) is int and proof["job_id"] == job_id) if "job_id" in proof else (
      proof.get("operation_id") == parent and "parent_operation_id" not in proof
    )
    if (proof.get("status") != "stopped" or proof.get("app_id") != name or proof.get("revision") != 0
        or proof.get("node_addr") != self.node_addr or proof.get("coordinator") != sender
        or proof.get("parent_operation_id", proof.get("operation_id")) != parent or not scope_matches
        or len(items) != 1 or items[0].get("signature") != "WORKER_APP_RUNNER"
        or items[0].get("instance_id") != instance_id or items[0].get("status") != "stopped"):
      return None  # Only this worker's own confirmed prior Git instance can authorize a start.
    commit = (items[0].get("runtime_artifacts") or {}).get("git_commit")
    return commit if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit) else None

  def _save_worker_inspection(self, name, operation, commit, **binding):
    """Queue a node-signed, single-challenge repair observation for replication.

    Parameters
    ----------
    name, commit : str
        Local pipeline and verified Git revision.
    operation, binding : dict
        Authenticated request and safe evidence fields for this inspection.

    Returns
    -------
    None
        Persists the observation for the reporting thread.

    Examples
    --------
    >>> service._save_worker_inspection(name, operation, commit, confirm_prior_stop=True)  # doctest: +SKIP
    """
    key = operation["operation_id"] + "|inspect"
    previous = self.records.get(key)
    self.records[key] = dict(operation_id=operation["operation_id"], attempt="inspect", app_id=name,
      job_id=operation["job_id"], revision=operation["revision"], coordinator=operation["coordinator"], node_addr=self.node_addr,
      challenge=operation["challenge"], expires_at=operation["expires_at"], sequence=(previous or {}).get("sequence", 0),
      updated_at=time.time(), peers=[operation["coordinator"]], aborted=False, active=False, status="observed",
      instances=[dict(signature="WORKER_APP_RUNNER", instance_id=operation["instance_id"], status="observed",
                      runtime_artifacts={"git_commit": commit})], **binding)
    try:
      self._save()  # Signing and CStore publication run outside the command handler.
    except OSError:
      # A failed journal write must not leave an observation available for publication.
      if previous is None:
        self.records.pop(key, None)
      else:
        self.records[key] = previous
      raise
    if binding.get("confirm_prior_stop") is True:
      # The exact stopped legacy instance must remain fenced while the coordinator prepares its start.
      self._legacy_repair_aborts.setdefault(name, set()).add((str(operation["job_id"]), 0))

  def check_worker_repair(self, name, get_current, operation, sender, validated, blockchain, business, retire_current):
    """Inspect a legacy worker, or check the same live evidence before retirement.

    Verify the runtime without holding the lifecycle lock during Docker or
    registry requests. Recheck the journal and configuration after the probe
    and retire only while the final checks and config change are under the lock.

    Parameters
    ----------
    name, sender : str
      Pipeline name and authenticated transport identity.
    get_current, retire_current : callable
      Read the canonical pipeline and apply a verified retirement respectively.
    operation : dict
      Authenticated coordinator command with the repair scope.
    validated : bool
      Transport signature verification result.
    blockchain, business : object
      Local registry reader and live plugin registry.

    Returns
    -------
    None
      Queues signed observations and invokes retirement only on exact evidence.

    Examples
    --------
    >>> service.check_worker_repair(name, get_current, command, sender, True, bc, manager, retire_current)  # doctest: +SKIP
    """
    inspect = operation.get("action") == "inspect_worker_v1"
    if validated is not True or not isinstance(sender, str) or sender != operation.get("coordinator"):
      return None  # Unauthenticated callers may neither observe nor retire a worker.
    if operation.get("node_addr") != self.node_addr or operation.get("attempt") != ("inspect" if inspect else "retire"):
      return None  # A forwarded command cannot target a different recipient or attempt.
    prefix = hashlib.sha256(sender.encode()).hexdigest()[:16] + "-"
    operation_id = operation.get("operation_id")
    parent = operation_id if inspect else operation.get("parent_operation_id")
    if any(not isinstance(value, str) or not re.fullmatch(prefix + r"[0-9a-f]{32}", value)
           for value in (parent, operation_id)):
      return None  # Each operation ID belongs to this sender, including the parent.
    if not inspect and parent == operation_id:
      return None  # A conditional successor cannot rewrite the blocked parent.
    challenge, expires = operation.get("challenge"), operation.get("expires_at")
    if not isinstance(challenge, str) or not re.fullmatch(r"[0-9a-f]{32}", challenge):
      return None
    if type(expires) is not int or not 0 < expires - time.time() <= REPAIR_MAX_FUTURE_SECONDS:
      return None  # The future bound accommodates clock skew and an expired request never acts locally.
    if type(operation.get("revision")) is not int or operation["revision"] != 0:
      return None  # This bounded repair handles untracked workers only.
    instance_id = operation.get("instance_id")
    if (not isinstance(instance_id, str) or not instance_id or type(operation.get("job_id")) is not int
        or business is None or operation.get("expected_previous_operation_id") is not None):
      return None
    # These registry and crypto calls are read-only and do not need the journal lock.
    try:
      member = blockchain.node_address_to_eth_address(sender).lower()
      if member not in {addr.lower() for addr in blockchain.get_eth_oracles() or []}:
        return None  # A regular whitelisted node cannot inspect or retire another workload.
      confirm_stop = operation.get("confirm_prior_stop") is True
      if not confirm_stop:
        seal = operation.get("config_seal")
        if not isinstance(seal, str) or not 1 <= len(seal) <= 2048 or not seal.isascii():
          return None  # Accept only bounded SDK ciphertexts.
        seal_hash = hashlib.sha256(seal.encode("ascii")).hexdigest()
        expected = blockchain.decrypt_str(seal, sender)
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
          return None
    except Exception:
      return None  # Missing live registry or invalid ciphertext cannot authorize a repair.

    def workers_for_pipeline():
      # Snapshot the manager's instance map before matching this pipeline.
      return [p for p in list(business.current_instances.values()) if p is not None and p.get_stream_id() == name]

    def worker_is_running(worker):
      thread = getattr(worker, "thread", None)
      return thread is not None and thread.is_alive()

    inspection_key = parent + "|inspect"
    retire_key = operation_id + "|retire"
    job_id = operation["job_id"]
    with self.lock:
      current = get_current()
      observed = self.records.get(inspection_key)
      if current.get(OPERATION_KEY) or time.time() >= expires or (inspect and observed and expires <= observed["expires_at"]):
        return None  # Discard superseded challenges and keep tracked workers out of repair preflight.
      workers = workers_for_pipeline()
      if confirm_stop:
        if not inspect or current or any(getattr(p, "thread", None) is None or worker_is_running(p) for p in workers) or any(
            r["app_id"] == name and r.get("active") and not r["aborted"] for r in self.records.values()):
          return None  # A past stop cannot attest that this worker is still vacant.
        proof = self.records.get(parent + "|retire", {})
        commit = self._repair_stop_commit(proof, name, job_id, instance_id, parent, sender)
        if commit:
          self._save_worker_inspection(name, operation, commit, confirm_prior_stop=True)
        return None  # The previously stopped worker needs no Docker inspection or config change.
      specs = current.get("DEEPLOY_SPECS", {})
      if (not isinstance(specs, dict) or current.get("NAME") != name
          or str(specs.get("job_id")) != str(job_id) or type(specs.get("revision", 0)) is not int
          or specs.get("revision", 0) != operation["revision"]):
        return None  # The exact prior job and revision must still occupy the named pipeline.
      plugins = current.get("PLUGINS", [])
      if (not isinstance(plugins, list) or len(plugins) != 1
          or not isinstance(plugins[0], dict) or plugins[0].get("SIGNATURE") != "WORKER_APP_RUNNER"
          or not isinstance(plugins[0].get("INSTANCES"), list) or len(plugins[0]["INSTANCES"]) != 1):
        return None  # Multiple plugins or instances require a different proof.
      instance = plugins[0]["INSTANCES"][0]
      if not isinstance(instance, dict) or instance.get("INSTANCE_ID") != instance_id or len(workers) != 1:
        return None
      worker = workers[0]
      if worker.get_signature() != "WORKER_APP_RUNNER" or worker.get_instance_id() != instance_id or not worker_is_running(worker):
        return None  # A stale BusinessManager entry cannot attest to a live worker.
      lists = [specs.get("current_target_nodes"), instance.get("BUILD_AND_RUN_COMMANDS"), instance.get("CHAINSTORE_PEERS")]
      if any(not isinstance(items, list) or not items or not all(isinstance(v, str) and v for v in items) for items in lists):
        return None  # Strictly limit the digest to the three documented ordered string lists.
      if worker.cfg_build_and_run_commands != lists[1] or worker.cfg_chainstore_peers != lists[2]:
        return None  # The persisted pipeline and actual runner must agree.
      if not _matches_repair_fingerprint(current, expected):
        return None  # Compare all private workload settings locally.
      encoded = json.dumps(lists, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
      digest = hashlib.sha256(encoded).hexdigest()
      prior_retire = self.records.get(retire_key)
      if inspect:
        now = time.monotonic()
        self._last_repair_inspection_by_job = {
          job: last for job, last in self._last_repair_inspection_by_job.items() if now - last < REPAIR_INSPECTION_INTERVAL
        }
        if job_id in self._last_repair_inspection_by_job:
          return None  # A broken or slow runtime must not receive repeated probes of the same job.
        self._last_repair_inspection_by_job[job_id] = now
      else:
        if prior_retire is not None and (prior_retire.get("status") == "stopped"
            or prior_retire.get("parent_operation_id") != parent or prior_retire.get("challenge") != challenge):
          return None  # A late retry cannot re-adopt a workload after the original receipt.
        if not observed or (observed.get("challenge"), observed.get("expires_at"), observed.get("order_digest"),
                             observed.get("config_seal_hash"), observed.get("app_id"), observed.get("job_id"),
                             observed["instances"][0]["instance_id"]) != (challenge, expires, digest, seal_hash, name, job_id, instance_id):
          return None  # Conditional retirement needs the same observation in the journal.
        if digest != operation.get("order_digest"):
          return None
      container = getattr(worker, "container", None)  # Snapshot local runtime identity before releasing the lock.

    try:
      commit = worker.read_deployment_git_commit()  # The bounded Docker read does not hold the journal lock.
    except Exception:
      return None
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
      return None
    with self.lock:
      workers = workers_for_pipeline()
      if (time.time() >= expires or get_current() is not current or len(workers) != 1 or workers[0] is not worker
          or getattr(worker, "container", None) is not container or not worker_is_running(worker)
          or worker.cfg_build_and_run_commands != lists[1] or worker.cfg_chainstore_peers != lists[2]
          or not _matches_repair_fingerprint(current, expected)
          or self.records.get(inspection_key) is not observed):
        return None  # A probe racing reconfiguration, replacement or a fresh challenge must not act.
      if inspect:
        self._save_worker_inspection(name, operation, commit, order_digest=digest, config_seal_hash=seal_hash)
        return None
      if (self.records.get(retire_key) is not prior_retire or (prior_retire and prior_retire["status"] == "stopped")
          or commit != operation.get("git_commit") or commit != observed["instances"][0]["runtime_artifacts"]["git_commit"]):
        return None  # Preserve any newer stop evidence and leave a changed Git workload running.
      evidence = {"parent_operation_id": parent, "challenge": challenge, "order_digest": digest, "config_seal_hash": seal_hash,
                  "git_commit": commit, "job_id": job_id}
      retire_current(current, dict(operation, action="retire"), evidence)

  def inspect_volume_capacity(self, name, operation, sender, validated, measure, data_folder, sign):
    """Sample prospective volume backing for the coordinator of a stopped deployment.

    Parameters
    ----------
    name, sender : str
      Pipeline name and authenticated sender.
    operation : dict
      Stopped attempt identity, worker and prospective storage layout.
    validated : bool
      Transport authentication result.
    measure, data_folder, sign : callable
      Edge-owned sampler, worker data directory accessor and worker signing function.

    Returns
    -------
    None
      Retains the latest signed observation of this retired attempt for fresh heartbeats.

    Examples
    --------
    >>> journal.inspect_volume_capacity("app", {}, None, False, None, None, None)
    """
    if not validated or not callable(measure) or operation.get("coordinator") != sender:
      return
    oid = operation.get("operation_id")
    if not isinstance(oid, str) or operation.get("node_addr") != self.node_addr or operation.get("attempt") != "retire":
      return
    key = oid + "|retire"
    rows = operation.get("volume_rows")
    if not isinstance(rows, list) or not rows or len(json.dumps(rows)) > 65536:
      return  # Bound filesystem inspection and the payload accepted by this optional probe.
    with self.lock:
      prior = self.records.get(key)
      if (not prior or not prior.get("active") or prior["status"] != "stopped" or prior["app_id"] != name
          or prior["coordinator"] != sender or prior["revision"] != operation.get("revision")
          or prior.get("job_id") != operation.get("job_id")):
        return  # Only the coordinator of this worker's active, stopped attempt may replace its measurement.
      if key not in self._volume_capacity_samples and len(self._volume_capacity_samples) >= 64:
        self._volume_capacity_samples.pop(next(iter(self._volume_capacity_samples)))  # Bound worker memory.
      observed = time.time()  # Bind freshness to the start of this measurement, independent of heartbeat timing.
      pending = (observed, None)  # Withdraw the previous fit until this remeasurement succeeds.
      self._volume_capacity_samples[key] = pending
    try:
      digest, fits = measure(data_folder(), name, self.node_addr, oid, rows)
      proof = dict(layout=digest, checked_at=observed, fits=fits)
      sign(proof, add_data=True, use_digest=True)  # Legacy heartbeat shadow mode does not enforce sender signatures.
    except Exception:
      return  # Failure leaves this attempt without a proof; a later probe may repair it.
    with self.lock:
      if (self._volume_capacity_samples.get(key) is pending and self.records.get(key) is prior
          and prior.get("active")):  # A newer probe or superseding start wins over a slow result.
        self._volume_capacity_samples[key] = (observed, proof)

  def volume_capacity_observations(self):
    """Repeat fresh storage proofs on direct heartbeats while their workers remain retired.

    Parameters
    ----------
    None

    Returns
    -------
    dict
      Opaque layout digests with observation times and boolean outcomes.

    Examples
    --------
    >>> journal.volume_capacity_observations()
    {}
    """
    if not self._volume_capacity_samples or not self.lock.acquire(blocking=False):
      return {}  # Do not delay the heartbeat behind journal or worker cleanup I/O.
    try:
      now = time.time()
      result = {}
      for key, (observed, proof) in list(self._volume_capacity_samples.items()):
        if not (0 <= now - observed <= 60 and self.records.get(key, {}).get("active")):
          del self._volume_capacity_samples[key]  # Stopped attempts and samples have independent lifetimes.
        elif proof is not None:
          result[proof["layout"]] = proof.copy()  # Reuse the signed time without sharing the cache with callers.
      return result
    finally:
      self.lock.release()

  def _matches_stopped_retirement(self, active, operation):
    """Match the actual previous deployment behind a completed local retirement.

    Parameters
    ----------
    active, operation : dict
      The journal entry retaining the name and the new deployment-scoped retire command.

    Returns
    -------
    bool
      Whether the original deployment, revision, job and fully stopped instances are accounted for.

    Examples
    --------
    >>> journal._matches_stopped_retirement(retired, deletion)  # doctest: +SKIP
    True
    """
    expected = operation.get("expected_previous_operation_id")
    if (not isinstance(expected, str) or not expected or operation.get("job_id") is None
        or active.get("attempt") != "retire" or active.get("status") != "stopped" or not active.get("aborted")
        or str(active.get("job_id")) != str(operation["job_id"]) or active.get("revision") != operation["revision"]):
      return False
    instances = active.get("instances") or []
    if not instances or any(item.get("status") != "stopped" for item in instances):
      return False
    if "retired_operation_id" in active:
      return active["retired_operation_id"] == expected  # This identity was saved when the worker retired that workload.
    identities = {(item["signature"], item["instance_id"]) for item in instances}
    # Old journals lack the link. Require exactly one possible tracked predecessor with the same complete placement.
    candidates = [row for row in self.records.values() if row.get("attempt") in ("deploy", "restore")
                  and row.get("app_id") == active["app_id"] and str(row.get("job_id")) == str(active["job_id"])
                  and row.get("revision") == active["revision"] and row.get("aborted") and not row.get("active")
                  and {(item["signature"], item["instance_id"]) for item in row.get("instances", [])} == identities]
    return len(candidates) == 1 and candidates[0]["operation_id"] == expected

  @staticmethod
  def _plugin_stop_evidence(plugin):
    """Read thread exit and workload cleanup evidence from a plugin.

    Native work finishes with its plugin cleanup. External work needs its own
    stop confirmation. An allocated but unstarted thread supplies no exit proof.

    Parameters
    ----------
    plugin : object
      Runtime object for a business plugin instance.

    Returns
    -------
    tuple of bool
      Whether its thread exited and whether its workload cleanup completed.

    Examples
    --------
    >>> DeploymentLifecycle._plugin_stop_evidence(object())
    (False, False)
    """
    thread = getattr(plugin, "thread", None)
    exited = thread is not None and not thread.is_alive() and getattr(thread, "ident", True) is not None
    cleanup_flag = ("_deployment_stopped" if getattr(plugin, "_deployment_external_workload", False)
                    else "_deployment_cleanup_complete")
    return exited, bool(getattr(plugin, cleanup_flag, False))

  def _has_conflicting_retirement_runtime(self, name, operation, runtime_instances):
    """Check for same-stream plugin state that invalidates a prior stop.

    A same-worker replacement can leave its old plugin in the journal's
    runtime map after BusinessManager removes the object. Only an inactive
    binding with no object, or an object that exited and completed cleanup,
    can be ignored in that map. The current manager snapshot must still
    match the retirement.

    Parameters
    ----------
    name : str
      Pipeline name on the worker.
    operation : dict
      New retirement whose previous deployment has been matched.
    runtime_instances : sequence
      Current plugin objects for this pipeline from BusinessManager.

    Returns
    -------
    bool
      Whether local runtime state requires fresh stop evidence.

    Examples
    --------
    >>> lifecycle._has_conflicting_retirement_runtime("app", retirement, [])  # doctest: +SKIP
    False
    """
    for (key, _, _), plugin in self.plugins.items():
      binding = self.records[key]  # The journal owns each tracked runtime alias.
      if binding["app_id"] != name:
        continue  # Other streams cannot supersede the retirement.
      if binding.get("active"):
        return True  # Preserve the construction fence even before a plugin is allocated.
      if plugin is not None and not all(self._plugin_stop_evidence(plugin)):
        return True  # An inactive record may still own live or unconfirmed work.
    for plugin in runtime_instances:
      binding = self.records.get(getattr(plugin, "_deployment_operation_key", None))
      if (not binding or binding["app_id"] != name or not self._matches_stopped_retirement(binding, operation)
          or not all(self._plugin_stop_evidence(plugin))):
        return True  # Only an exited object from a matching retirement is safe to ignore.
    return False

  def retire(self, name, current_config, operation, sender, validated, repair_evidence=None, *, runtime_instances=()):
    """Bind a retirement to the exact prior revision before stopping anything.

    Parameters
    ----------
    name : str
        Stable pipeline identity.
    current_config : dict
        Canonical local pipeline, or an empty mapping when absent.
    operation : dict
        Authenticated retire command metadata and prior revision precondition.
    sender : str
        Authenticated command sender.
    validated : bool
        Transport authorization result.
    repair_evidence : dict, optional
        Worker-verified evidence for conditional retirement.
    runtime_instances : sequence
        Current plugin objects for this pipeline, sampled under admission.

    Returns
    -------
    bool
        Whether removal of the current canonical configuration is authorized.

    Examples
    --------
    >>> lifecycle.retire("app", current, stop, sender, True)  # doctest: +SKIP
    True
    """
    specs = current_config.get("DEEPLOY_SPECS") or {}
    previous = current_config.get(OPERATION_KEY)
    mismatch = current_config and (
      str(specs.get("job_id")) != str(operation.get("job_id"))
      or specs.get("revision", 0) != operation["revision"]
      or (previous or {}).get("operation_id") != operation.get("expected_previous_operation_id")
    )
    bound = deepcopy(current_config) if current_config else {"NAME": name}
    bound[OPERATION_KEY] = operation
    with self.lock:
      if mismatch:
        # Publish the failed precondition without taking ownership of or
        # deleting the newer workload which caused the mismatch.
        bound["PLUGINS"] = []
        self.admit(bound, sender, validated, rejected=True)
        return False
      receipt = self.records.get(self.key(operation))
      retry_rejected = (receipt is not None and not receipt.get("active")
                        and (receipt.get("error") or {}).get("code") == "CONFIGURATION_REJECTED")
      if not current_config and (receipt is None or retry_rejected):
        # Config removal can precede physical shutdown. An earlier rejected request owns no workload either.
        active = next((record for record in self.records.values()
                       if record.get("active", False) and record["app_id"] == name), None)
        if active is not None:
          matches_occupant = (active["operation_id"] == operation.get("expected_previous_operation_id")
                              and active["revision"] == operation["revision"]
                              and (active.get("job_id") is None or str(active["job_id"]) == str(operation.get("job_id"))))
          matches_stopped = self._matches_stopped_retirement(active, operation) and not any(
              other is not active and other.get("active") and other.get("app_id") == name for other in self.records.values())
          if not (matches_occupant or matches_stopped):
            self.admit(bound, sender, validated, rejected=True)
            return False
          if matches_stopped and repair_evidence is None:
            identities = {(instance["signature"], instance["instance_id"]) for instance in active["instances"]}
            if any((plugin.get_signature(), plugin.get_instance_id()) not in identities for plugin in runtime_instances):
              self.admit(bound, sender, validated, rejected=True)
              return False  # The earlier proof cannot authorize cleanup of a different workload.
            if active.get("node_addr") == self.node_addr and not self._has_conflicting_retirement_runtime(name, operation, runtime_instances):
              return self.admit(bound, sender, validated, retry_retirement=retry_rejected, stopped_retirement=active)
          previous = active
          bound["PLUGINS"] = [{"SIGNATURE": instance["signature"],
                               "INSTANCES": [{"INSTANCE_ID": instance["instance_id"]}]}
                              for instance in active["instances"]]
        elif retry_rejected:
          return False  # An empty journal cannot turn a previous failed precondition into a successful shutdown.
      if not self.admit(bound, sender, validated, repair_evidence=repair_evidence, retry_retirement=retry_rejected):
        return False  # Admission can refuse a reused operation ID for a different job.
      if previous:
        # Persist the original deployment identity even when a later delete revalidates a stopped retirement.
        previous_id = operation.get("expected_previous_operation_id")
        if previous.get("attempt") == "retire" and previous_id == previous["operation_id"]:
          previous_id = previous.get("retired_operation_id")  # An exact journal-owner retry can itself refer to a retirement.
        if previous_id is not None:
          self.records[self.key(operation)]["retired_operation_id"] = previous_id
        previous_key = self.key(previous)
        prior_instances = {(item["signature"], item["instance_id"]): item
                           for item in self.records.get(previous_key, {}).get("instances", [])}
        for instance in self.records[self.key(operation)]["instances"]:
          prior = prior_instances.get((instance["signature"], instance["instance_id"]), {})
          for field in ("process_id", "process_bound", "source_mode"):
            if field in prior:
              instance[field] = prior[field]
          if prior.get("runtime_artifacts"):
            instance["runtime_artifacts"] = deepcopy(prior["runtime_artifacts"])
        if previous_key not in self.records:
          tombstone = deepcopy(self.records[self.key(operation)])
          tombstone.update(operation_id=previous["operation_id"], attempt=previous["attempt"],
                           revision=previous["revision"], coordinator=previous["coordinator"])
          self.records[previous_key] = tombstone
        self.records[previous_key]["aborted"] = True
        self.records[previous_key]["active"] = False
      self._save()
    return True

  def allowed(self, config):
    """Reject persisted configurations whose attempt was already aborted."""
    operation = config.get(OPERATION_KEY)
    if operation is None:
      retired = self._legacy_repair_aborts.get(config.get("NAME"))
      if retired is None:
        return True  # The common path for untracked jobs avoids the lifecycle lock entirely.
      with self.lock:
        specs = config.get("DEEPLOY_SPECS") or {}
        job_id = str(specs.get("job_id"))
        return ((config.get("NAME"), job_id) not in self._replacement_revisions
                and (job_id, specs.get("revision", 0)) not in retired)
    with self.lock:
      record = self.records.get(self.key(operation))
      return record is not None and record.get("active", False) and not record["aborted"]

  def stopped(self, config):
    """Check whether the journal recorded a stop for this exact local attempt.

    Parameters
    ----------
    config : dict
      Local tracked pipeline whose file may have survived a restart.

    Returns
    -------
    bool
      Whether the attempt was aborted and fully stopped.

    Examples
    --------
    >>> service.stopped(occupied_pipeline)  # doctest: +SKIP
    """
    operation = config[OPERATION_KEY]
    with self.lock:
      record = self.records.get(self.key(operation), {})
      return (record.get("aborted") is True and record.get("status") == "stopped"
              and (operation["attempt"] != "deploy" or record.get("instances") or record.get("stop_disposition") == NEVER_STARTED)
              and record.get("app_id") == config.get("NAME")
              and record.get("revision") == operation.get("revision")
              and record.get("coordinator") == operation.get("coordinator"))

  def allows_untracked_update(self, delta, current):
    """Check a whole legacy pipeline before it can merge into a repaired worker.

    Parameters
    ----------
    delta, current : dict
        Incoming untracked command and its current local pipeline.

    Returns
    -------
    bool
        Whether the unversioned command may reach ordinary config handling.

    Examples
    --------
    >>> service.allows_untracked_update({"NAME": "unrelated", "PLUGINS": []}, {})
    True
    """
    retired = self._legacy_repair_aborts.get(delta.get("NAME"))
    if retired is None:
      return True  # Preserve ordinary pipelines and partial runtime commands.
    with self.lock:
      incoming = (delta.get("DEEPLOY_SPECS") or {}).get("job_id")
      existing = (current.get("DEEPLOY_SPECS") or {}).get("job_id")
      # An old payload can omit its specs or inherit the tracked operation via a delta merge.
      return incoming is not None and (str(incoming), 0) not in retired and (str(existing), 0) not in retired

  def allows_instance_update(self, current):
    """Check the current target of an instance update after a repair.

    Instance deltas use the pipeline and instance names to address the local target.

    Parameters
    ----------
    current : dict
        The existing local pipeline configuration.

    Returns
    -------
    bool
        Whether the target accepts ordinary instance updates.

    Examples
    --------
    >>> service.allows_instance_update({"NAME": "unrelated"})
    True
    """
    # Ordinary targets retain their existing handling.
    if current.get("NAME") not in self._legacy_repair_aborts:
      return True
    # A stream with a repair fence only accepts instance deltas on an active tracked attempt.
    return current.get(OPERATION_KEY) is not None and self.allowed(current)

  @staticmethod
  def _runtime_artifacts(plugin):
    """
    Read the workload's cached runtime binding and keep only its exact, safe identifiers.

    A containerized plugin exposes what it actually runs through `get_deployment_runtime_artifacts`.
    The node signs these values into its report; the coordinator keeps them for a retired revision and
    sends them back when that revision must be restored. Only three fields pass, each only in its
    strict form, so nothing else a plugin returns (environment, credentials, free text) can leave
    the node this way.

    Parameters
    ----------
    plugin : object
      A business plugin instance, or any object; one without the getter has no binding.

    Returns
    -------
    dict
      The fields that are present and well formed among `image_id` (`sha256:` and 64 hex digits, the
      image's id in the node's Docker store), `image_ref` (`repository@sha256:...`, where a registry
      serves exactly that image) and `git_commit` (40 hex digits). Empty when the plugin exposes
      nothing or its getter raises.

    Notes
    -----
    `image_ref` is what lets a restored revision be pulled again on a node whose Docker store no
    longer holds the image: the image id alone names it only inside the store that had it. A
    coordinator or node on an older version ignores the field and behaves as before.

    Examples
    --------
    >>> DeploymentLifecycle._runtime_artifacts(container_app)
    {'image_id': 'sha256:9f2c...', 'image_ref': 'ghcr.io/acme/shop@sha256:4f1c...'}
    >>> DeploymentLifecycle._runtime_artifacts(native_plugin)
    {}
    """
    getter = getattr(plugin, "get_deployment_runtime_artifacts", None)
    if not callable(getter):
      return {}
    try:
      artifacts = getter()
      if not isinstance(artifacts, dict):
        return {}
      result = {}
      image_id = artifacts.get("image_id")
      commit = artifacts.get("git_commit")
      if isinstance(image_id, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        result["image_id"] = image_id
      # Where a registry serves exactly that image. Reported so that a restoration can pull the image
      # again when the node's Docker store lost it; before, only the store-local id travelled.
      image_ref = artifacts.get("image_ref")
      if isinstance(image_ref, str) and re.fullmatch(
          r"(?:[\w.\-]+(?::\d+)?/)?[\w.\-/]+@sha256:[0-9a-f]{64}", image_ref, re.ASCII):
        # A repository (with an optional registry host and port) and a digest, and nothing else: a ":"
        # is accepted only as the registry port, so no tag, no credentials and no free text pass.
        result["image_ref"] = image_ref
      if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit):
        result["git_commit"] = commit
      return result
    except Exception:
      return {}

  def attach(self, config, signature, instance_id, plugin, plugin_class=None):
    """Journal construction ownership and associate a runtime instance.

    Parameters
    ----------
    config : dict
        Accepted pipeline carrying the operation identity.
    signature : str
        Resolved plugin signature.
    instance_id : str
        Instance identity within the pipeline.
    plugin : object or None
        Constructed runtime, or None before construction begins.
    plugin_class : type or None
        Successfully resolved class, supplied before its constructor runs.
        External workload ownership must be declared on the class.
    """
    operation = config.get(OPERATION_KEY)
    if operation is None:
      return
    with self.lock:
      key = self.key(operation)
      self.plugins[(key, signature, instance_id)] = plugin
      record = self.records[key]
      for instance in record["instances"]:
        if (instance["signature"], instance["instance_id"]) == (signature, instance_id):
          instance["possibly_started"] = True
          workload_owner = plugin if plugin is not None else plugin_class
          if workload_owner is not None:
            # Old journals have no mode. BusinessManager reads it from the persisted pipeline at startup.
            if self.source_modes and plugin is not None and getattr(plugin, "_deployment_source_mode", None):
              instance["source_mode"] = plugin._deployment_source_mode
              # Older nodes could journal a dead thread during shutdown after confirming readiness.
              # A freshly constructed runner now owns that workload and will report its own health.
              if (plugin._deployment_source_mode == "following" and self.records[key].get("ready_reported")
                  and (instance.get("error") or {}).get("code") == "PLUGIN_EXECUTION_FAILED"):
                instance.update(status="initializing", error=None)
            elif not self.source_modes:
              instance.pop("source_mode", None)  # A runtime downgrade withdraws the capability.
            instance["process_id"] = self.process_id
            instance["process_bound"] = getattr(workload_owner, "_deployment_external_workload", False) is False
          self._capture_runtime_artifacts(record, instance, plugin)
      self._save()

  def _capture_runtime_artifacts(self, record, instance, plugin):
    """Capture cached runtime artifacts without replacing an inspected repair pin.

    Parameters
    ----------
    record, instance : dict
        Local operation and its instance within the durable journal.
    plugin : object or None
        Runtime exposing the cached artifact getter.

    Returns
    -------
    bool
        Whether the runtime exposed safe identifiers in this observation.

    Examples
    --------
    >>> service._capture_runtime_artifacts(record, instance, plugin)  # doctest: +SKIP
    """
    artifacts = self._runtime_artifacts(plugin)  # The cache can be incomplete before readiness.
    if not artifacts:
      return False
    if record["attempt"] == "retire" and record.get("parent_operation_id"):
      # The live Git check at conditional retirement has precedence over cached bindings.
      artifacts.pop("git_commit", None)
      instance.setdefault("runtime_artifacts", {}).update(artifacts)
    else:
      instance["runtime_artifacts"] = artifacts
    return True

  def fail(self, config, signature=None, instance_id=None, code="PLUGIN_INIT_FAILED"):
    """Record a safe lifecycle failure without copying exception/secret text."""
    operation = config.get(OPERATION_KEY)
    if operation is None:
      return
    with self.lock:
      record = self.records.get(self.key(operation))
      if record is None or record["aborted"]:
        return
      record["status"] = "failed"
      for instance in record["instances"]:
        if signature is None or (instance["signature"], instance["instance_id"]) == (signature, instance_id):
          instance["status"] = "failed"
          instance["error"] = {"code": code, "message": ERRORS[code]}
          if code in ("PLUGIN_LOAD_FAILED", "CONFIGURATION_REJECTED"):
            instance["possibly_started"] = False
      self._save()

  def _observe(self, key, record):
    """
    Aggregate plugin evidence into one attempt's record without executing plugin workload methods.

    An aborted attempt moves its instances to "stopping", and to "stopped" once the stop is proven.
    Otherwise each instance takes its plugin's state: "failed" with a fixed error code, "ready", or the
    plugin's own progress status. A failure is kept for the attempt, except a start or image failure
    (`RECOVERABLE_ERRORS`) whose plugin is ready again and no longer holds an error code: the runner
    retried, reported a new status after the failure (which clears the code) and the workload runs, so
    the instance leaves "failed" and the record's status is computed again from its instances. A ready
    plugin that still holds an error code (it reported nothing new since the failure, as after a build
    command that failed) stays "failed" with the code it holds.

    Parameters
    ----------
    key : str
      The attempt identity, "operation_id|attempt".
    record : dict
      The journal record of that attempt; it is updated in place.

    Returns
    -------
    None
      Statuses, errors and runtime artifacts are written into `record`.

    Raises
    ------
    Exception
      Whatever the scoped cleanup callback or a plugin's readiness check raises; `publish` isolates it to
      this record.

    Examples
    --------
    >>> lifecycle._observe("operation|deploy", record)  # a failed start, then "starting" and ready
    >>> record["status"], record["instances"][0]["error"]
    ('ready', None)

    Notes
    -----
    A record whose ready report was confirmed is no longer published (NetMon owns workload liveness from
    then on), so a later change of its status stays in the node's journal.
    """
    # Set when this pass takes an instance off a start or image failure, so the record's status follows.
    recovered = False
    for instance in record["instances"]:
      if self._stop.is_set():
        return  # An in-progress Docker cleanup may finish, but shutdown must not start another.
      if record["aborted"] and instance["status"] == "stopped":
        # Stop evidence remains valid after releasing the runtime object.
        continue
      if not record["aborted"] and record.get("ready_reported") and instance.get("source_mode") != "following":
        continue  # Only the source-following members of a confirmed mixed rollout keep reporting.
      plugin = self.plugins.get((key, instance["signature"], instance["instance_id"]))
      captured = self._capture_runtime_artifacts(record, instance, plugin)
      if plugin is None:
        if record["aborted"]:
          # Native threads from an earlier process cannot survive its exit.
          # Unknown classes and external runners still need scoped cleanup.
          if not instance.get("possibly_started", False):
            instance["status"] = "stopped"
          elif (instance.get("process_bound") is True and instance.get("process_id")
                and instance["process_id"] != self.process_id):
            instance["status"] = "stopped"
          elif record.get("active", False) and self._cleanup is not None:
            # Hold the admission lock across scoped orphan cleanup: a new
            # attempt with the same deterministic workload name cannot be
            # admitted while the old attempt is being reaped.
            if self._cleanup(record["app_id"], instance["signature"], instance["instance_id"]):
              instance["status"] = "stopped"
        continue
      thread_dead, stopped = self._plugin_stop_evidence(plugin)
      if record["aborted"]:
        if thread_dead and not stopped and record.get("active", False) and self._cleanup is not None:
          stopped = self._cleanup(record["app_id"], instance["signature"], instance["instance_id"])
          if stopped:
            # BusinessManager's replacement barrier reads this same evidence.
            plugin._deployment_stopped = True
        instance["status"] = "stopped" if thread_dead and stopped else "stopping"
        continue
      # Source-following workloads can recover as new revisions arrive, including before readiness.
      follows_source = instance.get("source_mode") == "following"
      if instance["status"] == "failed":
        # A rejected command or an infrastructure failure stays terminal; an image or start retry can become ready.
        failure_code = (instance.get("error") or {}).get("code")
        if not (follows_source and failure_code in SOURCE_FAILURES) and (
          failure_code not in RECOVERABLE_ERRORS or not plugin.is_plugin_ready()
        ):
          continue
        # The record's "failed" is computed again below; another failed instance keeps it.
        recovered = True
      instance["error"] = None  # A recovered workload must not carry the previous failure.
      if follows_source:
        if not captured:
          instance.pop("runtime_artifacts", None)  # Do not display the previous process as running.
        branch = getattr(plugin, "branch", None) if instance["signature"].upper() == "WORKER_APP_RUNNER" else None
        if isinstance(branch, str) and branch:
          instance["source_branch"] = branch
        if getattr(plugin, "_deployment_source_error", None) == "SOURCE_UNREACHABLE":
          instance["source_error"] = "SOURCE_UNREACHABLE"  # Polling trouble can coexist with readiness.
        else:
          instance.pop("source_error", None)
      failure = getattr(plugin, "_deployment_error_code", None)
      if failure or thread_dead:
        if failure not in ERRORS or (thread_dead and follows_source and failure in SOURCE_FAILURES):
          failure = "PLUGIN_EXECUTION_FAILED"  # A dead runner cannot observe a new source.
        instance["status"] = "failed"
        instance["error"] = {"code": failure, "message": ERRORS[failure]}
      elif getattr(plugin, "_deployment_status", None) == "failed":
        instance["status"] = "failed"
        instance["error"] = {"code": "WORKLOAD_START_FAILED", "message": ERRORS["WORKLOAD_START_FAILED"]}
      elif plugin.is_plugin_ready():
        instance["status"] = "ready"
      else:
        instance["status"] = getattr(plugin, "_deployment_status", "starting")
    statuses = [instance["status"] for instance in record["instances"]]
    if record["aborted"]:
      record["status"] = "stopped" if all(status == "stopped" for status in statuses) else "stopping"
    # Recompute after a successful retry or a new source-following runner, while command errors stay terminal.
    elif record["status"] != "failed" or (not record.get("error") and (
      recovered or any(item.get("source_mode") == "following" for item in record["instances"])
    )):
      record["status"] = "failed" if "failed" in statuses else "ready" if statuses and all(status == "ready" for status in statuses) else "starting"

  def publish(self, setter, signer):
    """Persist, sign and retry node snapshots outside the main/plugin loops.

    A snapshot is published only when its observable state changes, and is
    retried until a write is confirmed. Once a ready snapshot of an attempt is
    confirmed for a bound workload, only retirement and stop remain reportable.
    Source-following attempts continue to publish changes in status and version.

    Parameters
    ----------
    setter : callable
        CStore runtime setter; bounded waits and explicit peers are supplied.
    signer : callable
        Blockchain signing function accepting add_data and use_digest.

    Returns
    -------
    None
      Stops taking observations when shutdown begins.

    Raises
    ------
    RuntimeError
        After every record had its publication opportunity, when observing a workload failed.

    Notes
    -----
    A write that ends in a refusal (the setter's outcome word starts with ``refused_``) is reported in one red
    line per snapshot: the attempt, its sequence, the word, and whether the record's node address is this
    node's. What follows depends on whether a higher sequence can clear the refusal:

    - it cannot for ``refused_token`` and ``refused_readonly`` (the stored record belongs to another writer)
      and for ``refused_versioned`` on a record whose node address is not this node's (the signed-record rule
      refuses the address itself): that snapshot is not bumped, saved, signed or written again until it
      changes or the node restarts;
    - it can for ``refused_versioned`` at the node's own address (the store holds the record at a higher
      sequence, which the bumps catch up with) and it may for a refusal by the peers: those keep the retry of
      every pass, as a write that was only left unconfirmed does.

    Before, every refused snapshot was retried at every pass for good: one sequence bump, one journal save
    with its two fsyncs, one signature and one refused write per second, with no line in the log.

    Examples
    --------
    >>> lifecycle.publish(setter, signer)   # the reporter thread, once a second
    """
    with self.lock:
      pending = []
      stopped_plugins = set()
      observation_failed = False
      for key, record in self.records.items():
        if self._stop.is_set():
          break
        # Do not refresh timestamps for historical readiness without observing
        # that workload. Only a rejected command needs an inactive failure report.
        if record["attempt"] == "inspect":
          if time.time() >= record["expires_at"]:
            continue  # Expired previews have no dispatch or retry obligations.
        elif record.get("stop_disposition") == NEVER_STARTED:
          if (record["attempt"] != "deploy" or record.get("active") is not False or record.get("aborted") is not True
              or record["status"] != "stopped" or record["instances"] != [] or record["node_addr"] != self.node_addr):
            continue  # Only an intact receipt can attest this worker once its node identity has changed.
        elif record["attempt"] == "deploy" and record["aborted"] and not record["instances"]:
          continue  # An empty legacy deploy stop has no affirmative shutdown or never-started evidence.
        elif not record.get("active", False) and "error" not in record:
          continue
        if record.get("active", False):
          try:
            if record["aborted"]:
              self._observe(key, record)  # Orphan cleanup holds admission, but cannot report execution failure.
            else:
              with self._observation_lock:
                if self._stop.is_set():
                  break
                self._observe(key, record)
          except Exception:
            # One workload's observer/reaper cannot withhold other jobs' reports.
            observation_failed = True
            continue
          if self._stop.is_set():
            break  # Do not publish a snapshot interrupted partway through observation.
        if record["aborted"]:
          for instance in record["instances"]:
            if instance["status"] == "stopped":
              plugin = self.plugins.get((key, instance["signature"], instance["instance_id"]))
              if plugin is not None:
                stopped_plugins.add(id(plugin))
        elif record.get("ready_reported", False) and not any(
          item.get("source_mode") == "following" for item in record["instances"]
        ):
          continue
        # Local delivery bookkeeping has no effect on the report's content.
        fingerprint = self._report_fingerprint(record)
        if self._published.get(key) == fingerprint:
          continue
        if self._refused.get(key) == (fingerprint, True):
          # Refused for a reason no higher sequence can clear, and unchanged since: no bump, save, sign or write.
          continue
        record["sequence"] += 1
        record["updated_at"] = time.time()
        pending.append((key, deepcopy(record), deepcopy(fingerprint)))
      if pending:
        self._save()
      if stopped_plugins:
        # Retirement may retain the same object under both deploy and retire
        # identities. Release all aliases only after stop evidence is persisted.
        self.plugins = {key: plugin for key, plugin in self.plugins.items()
                        if id(plugin) not in stopped_plugins}
      # Retiring an attempt also retires its replay cache, even if its next write cannot be confirmed.
      for key, (_, report, _) in list(self._source_delivery.items()):
        # A stopped attempt can still owe its exact report to the coordinator.
        current = self.records[key]
        if (current["sequence"] != report["sequence"] or
            (report["status"] not in TERMINAL_REPORT_STATES and (current["aborted"] or not current.get("active")))):
          del self._source_delivery[key]
    # Stop and failure reports drive coordinator decisions; do not queue them
    # behind writes that may each wait PUBLISH_TIMEOUT for unreachable peers.
    pending.sort(key=lambda item: not (item[1]["aborted"] or item[1]["status"] == "failed"))
    acknowledged = []
    for key, record, fingerprint in pending:
      if self._stop.is_set():
        break  # Shutdown should wait only for the current write.
      # A superseded snapshot must never be replayed while its replacement awaits confirmation.
      self._source_delivery.pop(key, None)
      ready = record["status"] == "ready" and not record["aborted"]
      # Both stopped workloads and terminal errors can finish a coordinator operation.
      terminal = record["status"] in TERMINAL_REPORT_STATES
      peers = record.pop("peers")
      record.pop("aborted")
      record.pop("active")
      record.pop("ready_reported", None)
      # A local acknowledgement is not part of the signed report.
      record.pop("ready_coordinator_confirmed", None)
      # Terminal checkpoints are private journal state as well.
      record.pop("terminal_report_digest", None)
      record.pop("retired_operation_id", None)  # Only the local worker consumes this private precondition.
      record.pop("legacy_predecessor_key", None)  # Only the worker recovers an interrupted canonical config write.
      for instance in record["instances"]:
        instance.pop("possibly_started", None)
        instance.pop("process_id", None)
        instance.pop("process_bound", None)
      signer(record, add_data=True, use_digest=True)
      field = key + "|" + self.node_addr
      prefix = "hs:" + hashlib.sha256(OBSERVATION_HKEY.encode()).hexdigest()[:10] + ":"
      success = True
      # The setter writes here how the last write ended (its outcome word), on every path.
      info = {}
      for field_name in (field + "|" + str(record["sequence"] % 8), field):
        if self._stop.is_set():
          success = False  # A partial publication is retried on the next node start.
          break
        storage_key = prefix + base64.urlsafe_b64encode(field_name.encode()).decode()
        # One unconfirmed write already fails the snapshot; skip the second wait.
        success = success and setter(storage_key, record, owner=self.node_addr, readonly=True,
                                     peers=peers, include_default_peers=False,
                                     # result_info: the outcome word tells a refusal from a write that was only
                                     # left unconfirmed.
                                     timeout=PUBLISH_TIMEOUT, max_retries=0, result_info=info)
      if success:
        self._published[key] = fingerprint
        # Runtimes with a peer-session reader can distinguish the designated coordinator from the quorum.
        track_delivery = self._peer_session is not None and self._confirmed_peers is not None
        # A standalone journal caller without peer information uses its setter's confirmation.
        confirmed = self._confirmed_peers(storage_key) if track_delivery else peers
        # Source-following apps keep all recipients current. A bound app must reach its coordinator.
        following = any(instance.get("source_mode") == "following" for instance in record["instances"])
        coordinator = record["coordinator"]
        # A same-node coordinator reads the stored value directly without a network acknowledgement.
        coordinator_confirmed = coordinator in confirmed or coordinator == self.node_addr
        # Keep following reports up to date while the attempt is active.
        following_live = following and fingerprint.get("active") and not fingerprint["aborted"]
        # A pending terminal stop can be inactive or aborted and still need delivery to its coordinator.
        if track_delivery and (following_live or ready or (terminal and not coordinator_confirmed)):
          # A bulk write can succeed with only one acknowledgement. Keep the exact signed current field
          # for the other recipients; never refresh its sequence, timestamp or eight history slots.
          recipients = peers if following_live else [coordinator]
          # Keep the coordinator eligible for replay after a reconnect, even if it confirmed this publication.
          due = {peer: None if peer in confirmed else (time.monotonic() + PUBLISH_TIMEOUT, 0, False)
                 for peer in recipients if peer != self.node_addr}
          self._source_delivery[key] = (storage_key, record, due)
        if (ready or terminal) and coordinator_confirmed:
          # Only the coordinator can complete the report checkpoint.
          acknowledged.append((key, record["sequence"], record["status"]))
      elif info and info["outcome"].startswith("refused_"):
        # Whether the record carries this node's address: with another one, the signed-record rule refuses it
        # whatever its sequence.
        own = record["node_addr"] == self.node_addr
        # Final: the stored record has another token or owner, or the address is not this node's. A refusal at
        # the node's own address (the store holds a higher sequence) or by the peers keeps its retry.
        final = info["outcome"] in ("refused_token", "refused_readonly") or (
          info["outcome"] == "refused_versioned" and not own)
        if self._refused.get(key) != (fingerprint, final):
          # Remembered first, so each refused snapshot is reported once, not at every pass.
          self._refused[key] = (fingerprint, final)
          # One red line: the attempt, its sequence, the store's word, whether the address is this node's (the
          # address itself is not printed), and what happens next.
          self._report("Deployment report {} (sequence {}) was refused by the chain store: {}; node address {}; {}.".format(
            key, record["sequence"], info["outcome"], "matches" if own else "differs",
            "not retried until the report changes" if final else "retried each pass"), color='r')
    if not self._stop.is_set():
      # New reports take precedence over a bounded repair of a previously signed current field.
      acknowledged.extend(self._repair_source_delivery(setter))
    if acknowledged:
      self._save_report_deliveries(acknowledged)
    if observation_failed:
      # Preserve the worker's existing throttled error notification after all
      # independently observed jobs have had their publication opportunity.
      raise RuntimeError("Deployment workload observation failed; retrying.")

  @staticmethod
  def _report_fingerprint(record):
    """Return journal content relevant to report identity.

    Ignore the publication sequence, timestamp and local delivery metadata.

    Parameters
    ----------
    record : dict
      Local attempt journal entry.

    Returns
    -------
    dict
      Report content and routing state that can supersede a previous publication.

    Examples
    --------
    >>> DeploymentLifecycle._report_fingerprint({"sequence": 2, "status": "stopped"})
    {'status': 'stopped'}

    Notes
    -----
    Routing changes can supersede delivery proof even when the workload
    observation itself did not change. The result shares nested values
    with the input record.
    """
    # One projection is used for the publish loop and restart recovery.
    return {name: value for name, value in record.items()
            if name not in ("sequence", "updated_at", "ready_reported", "ready_coordinator_confirmed",
                            "terminal_report_digest")}

  @staticmethod
  def _delivery_digest(content):
    """Fingerprint the identity or content of a coordinator-confirmed report.

    Use a deterministic encoding so reloading the journal preserves identity.

    Parameters
    ----------
    content : dict
      Attempt identity or report and routing content without delivery metadata.

    Returns
    -------
    str
      Hex digest for the separate delivery checkpoint.

    Raises
    ------
    TypeError or ValueError
      The input is not serializable by the JSON encoder.

    Examples
    --------
    >>> len(DeploymentLifecycle._delivery_digest({"status": "stopped"}))
    64

    Notes
    -----
    Sorted keys and compact separators make the digest independent of field
    insertion order and JSON spacing.
    """
    # The journal already uses JSON for these fields.
    return hashlib.sha256(json.dumps(content, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

  def _delivery_checkpoint(self, record, kind):
    """Bind a delivery receipt to the journal attempt and report generation.

    Readiness uses the fixed attempt identity and generation because startup
    normalizes its runtime observations. Terminal delivery also binds all
    report content and routing so a changed stop or failure is replayed.

    Parameters
    ----------
    record : dict
      Persisted attempt record.
    kind : str
      Ready or terminal delivery receipt.

    Returns
    -------
    list
      Ready proof contains sequence, timestamp and an attempt identity digest.
      Terminal proof contains sequence and a digest that includes the timestamp.

    Raises
    ------
    KeyError
      A required attempt identity or report generation field is absent.
    TypeError or ValueError
      The identity or report data cannot be encoded as JSON.

    Examples
    --------
    >>> journal._delivery_checkpoint(journal.records["operation|deploy"], "ready")  # doctest: +SKIP

    Notes
    -----
    The receipt holds no signed payload. A terminal report can regain proof
    after a rollback increments its sequence and the coordinator acknowledges
    that generation.
    """
    if kind == "ready":
      # The attempt identity also remains stable while a following workload publishes newer observations.
      content = {field: record[field] for field in (
        "operation_id", "attempt", "revision", "app_id", "node_addr", "coordinator",
      )}
      return [record["sequence"], record["updated_at"], self._delivery_digest(content)]
    # The timestamp and sequence distinguish a newly signed terminal report from a restored old one.
    content = dict(self._report_fingerprint(record), updated_at=record["updated_at"])
    return [record["sequence"], self._delivery_digest(content)]

  def _has_ready_delivery(self, key, record):
    """Check for readiness acknowledged by the coordinator of this attempt.

    A following workload can publish newer observations after it first becomes
    ready. Its historical receipt still belongs to the same running attempt.

    Parameters
    ----------
    key : str
      Local journal key.
    record : dict
      Attempt record before startup resets runtime observations.

    Returns
    -------
    bool
      Whether the supplied record has matching coordinator delivery proof.

    Raises
    ------
    KeyError
      A structurally valid receipt has a journal record missing an identity
      or generation field.

    Examples
    --------
    >>> journal._has_ready_delivery("operation|deploy", journal.records["operation|deploy"])  # doctest: +SKIP

    Notes
    -----
    A receipt for the same generation must match the exact timestamp and
    identity. Only an attempt with a source-following instance can reuse a
    receipt from an earlier generation.
    """
    receipt = self._delivery_receipts.get(key, {}).get("ready")
    # A malformed or future receipt cannot establish a prior coordinator acknowledgement.
    if (not isinstance(receipt, list) or len(receipt) != 3
        or type(receipt[0]) is not int or receipt[0] <= 0):
      return False
    current = self._delivery_checkpoint(record, "ready")
    if receipt == current:
      return True
    # Only following instances publish newer reports while retaining the readiness flag.
    return (receipt[0] < current[0] and receipt[2] == current[2]
            and any(instance.get("source_mode") == "following" for instance in record["instances"]))

  def _save_report_deliveries(self, acknowledgements):
    """Persist ready or terminal observations acknowledged by their coordinators.

    Ignore a receipt if the attempt changed before the journal lock was acquired.

    Parameters
    ----------
    acknowledgements : iterable of tuple
      Attempt key, confirmed sequence and reported status.

    Returns
    -------
    None

    Raises
    ------
    OSError
      The journal or its receipt file could not be persisted.

    Examples
    --------
    >>> journal._save_report_deliveries([("operation|deploy", 1, "stopped")])  # doctest: +SKIP

    Notes
    -----
    Required changes to the old-readable journal are committed before proof
    in the separate receipt file. An I/O failure evicts the affected
    publication cache entries so a later pass can re-establish delivery.
    """
    with self.lock:
      # Only readiness needs to update the old journal's ready flag. All proof goes to the receipt file.
      ready_updates, receipt_updates = {}, {}
      for key, sequence, status in acknowledgements:
        # The latest journal state may have changed while network writes were in flight.
        record = self.records.get(key)
        if record is None or record["sequence"] != sequence or record["status"] != status:
          continue
        # Match the full observation to the one that actually reached its recipients.
        fingerprint = self._report_fingerprint(record)
        if self._published.get(key) != fingerprint:
          continue
        if status == "ready" and not record["aborted"]:
          # The legacy flag is understood by older writers and already excluded from their signed wire format.
          kind = "ready"
          if not record.get("ready_reported"):
            # Stage the first durable readiness acknowledgement in the primary journal.
            ready_updates[key] = dict(record, ready_reported=True)
        elif status in TERMINAL_REPORT_STATES:
          # Terminal proof belongs only in the separate receipt file.
          kind = "terminal"
        else:
          continue
        # Keep both proof types when a following attempt moves between ready and failed.
        entry = receipt_updates.get(key, self._delivery_receipts.get(key, {}))
        # Store proof for the report generation acknowledged by the coordinator.
        checkpoint = self._delivery_checkpoint(record, kind)
        if entry.get(kind) != checkpoint:
          # Avoid rewriting an identical receipt.
          receipt_updates[key] = {**entry, kind: checkpoint}
      if ready_updates or receipt_updates:
        try:
          # Commit the journal first. New readers still require matching proof for any new ready flag.
          if ready_updates:
            self._save({**self.records, **ready_updates})
          # The report itself is already durable before signing, so a terminal receipt needs only this write.
          if receipt_updates:
            self._save_json(self._delivery_path, {**self._delivery_receipts, **receipt_updates})
        except OSError:
          # A later publication can reacquire delivery proof if saving this checkpoint failed.
          for key in ready_updates.keys() | receipt_updates.keys():
            self._published.pop(key, None)
          raise
        # The worker can suppress delivery in memory only after both required writes complete.
        self.records.update(ready_updates)
        # Commit the same proof in memory that is now available to a restarted worker.
        self._delivery_receipts.update(receipt_updates)
        for key in receipt_updates:
          record = self.records[key]
          if record["status"] in TERMINAL_REPORT_STATES and (
            record["aborted"] or not any(instance.get("source_mode") == "following" for instance in record["instances"])
          ):
            # Once the coordinator has it, a historical terminal receipt needs no reconnect replay.
            self._source_delivery.pop(key, None)

  def _repair_source_delivery(self, setter):
    """Replay one current field to an oracle that missed it or restarted.

    Check for delayed confirmations before selecting one due repair.
    A peer's new session invalidates its earlier acknowledgement.

    Parameters
    ----------
    setter : callable
      CStore writer supporting a single destination and bounded confirmation wait.

    Returns
    -------
    list of tuple
      Attempt keys, sequences and statuses acknowledged by their coordinators.
      A failed coordinator transfer remains queued with a longer retry interval after the initial attempts.

    Raises
    ------
    Exception
      Errors from the confirmation lookup or the selected CStore write are
      propagated to the publication worker.

    Examples
    --------
    >>> journal._repair_source_delivery(setter)  # doctest: +SKIP

    Notes
    -----
    One pass sends at most one targeted write with a two-second confirmation
    timeout. Previous-session acknowledgements cannot complete a forced repair.
    """
    now = time.monotonic()
    peers = {peer for _, _, recipients in self._source_delivery.values() for peer in recipients}
    sessions = {}
    self._peer_sessions = {peer: session for peer, session in self._peer_sessions.items() if peer in peers}
    returning = set()
    for peer in peers:
      try:
        online, uptime = self._peer_session(peer)
      except Exception:
        # A monitor error says nothing about this peer's session and cannot block other destinations.
        continue
      sessions[peer] = (online, uptime)
      previous = self._peer_sessions.get(peer)
      if previous is not None and online and (
        not previous[0] or (uptime is not None and previous[1] is not None and uptime < previous[1])
      ):
        returning.add(peer)  # A peer can restart between heartbeats without appearing offline.
    self._peer_sessions.update(sessions)
    transfer = None
    # Delayed and targeted coordinator confirmations are equally valid.
    acknowledged = []
    for key, (storage_key, report, recipients) in self._source_delivery.items():
      for peer, pending in recipients.items():
        if peer in returning:
          pending = recipients[peer] = (now, 0, True)  # Ignore confirmations predating a peer restart.
        if pending is None or pending[0] > now or not sessions.get(peer, (False, None))[0]:
          continue
        due, tries, force = pending
        if not force and peer in self._confirmed_peers(storage_key):
          recipients[peer] = None  # The broadcast acknowledgement arrived after quorum; no replay needed.
          if peer == report["coordinator"] and (report["status"] == "ready" or report["status"] in TERMINAL_REPORT_STATES):
            # A delayed acknowledgement completes delivery without sending a duplicate.
            acknowledged.append((key, report["sequence"], report["status"]))
        elif transfer is None or due < transfer[0]:
          # Keep the journal key with the one transfer allowed in this pass.
          transfer = (due, key, peer, storage_key, report, recipients, tries)
    if transfer is not None and not self._stop.is_set():
      _, key, peer, storage_key, report, recipients, tries = transfer
      # Debiting the budget before calling the setter also bounds failures that raise.
      tries += 1
      retry_after = SOURCE_REPLAY_INTERVAL if tries < SOURCE_REPLAY_LIMIT else SOURCE_COORDINATOR_REPLAY_INTERVAL
      needs_retry = tries < SOURCE_REPLAY_LIMIT or peer == report["coordinator"]
      recipients[peer] = (now + retry_after, min(tries, SOURCE_REPLAY_LIMIT), True) if needs_retry else None
      info = {}  # Only an installed targeted write can accept a late positive reply from this peer.
      delivered = setter(storage_key, report, owner=self.node_addr, readonly=True, peers=[peer],
                         include_default_peers=False, timeout=2, max_retries=0, require_target_ack=True, result_info=info)
      if not delivered and needs_retry and info.get("outcome") == "unconfirmed":
        # The target record replaced the previous session's proof before entering its confirmation wait.
        recipients[peer] = (now + retry_after, min(tries, SOURCE_REPLAY_LIMIT), False)
      if delivered:
        recipients[peer] = None
        if peer == report["coordinator"] and (report["status"] == "ready" or report["status"] in TERMINAL_REPORT_STATES):
          # A targeted delivery completes the original observation.
          acknowledged.append((key, report["sequence"], report["status"]))
    return acknowledged

  def start(self, setter_provider, signer, report_error, cleanup=None, peer_session=None, confirmed_peers=None):
    """
    Start an independent bounded publication worker once CStore is ready.

    The worker runs ``publish`` once a second for as long as the chain-store setter is available. Calling this
    again while the worker exists does nothing.

    Parameters
    ----------
    setter_provider : callable
        Returns the chain-store setter, or None while the chain store is not ready.
    signer : callable
        Blockchain signing function, passed to ``publish``.
    report_error : callable
        Log method taking a text and a ``color`` keyword. It gets the throttled "publication failed" line
        (at most one per 60 s) and one red line per report snapshot the chain store refuses.
    cleanup : callable, optional
        Workload cleanup used when an aborted attempt's plugin is gone. Default None.
    peer_session : callable, optional
        Returns current reachability and uptime for one report recipient.
    confirmed_peers : callable, optional
        Returns the recipients that acknowledged the current value stored under the key.

    Returns
    -------
    None

    Raises
    ------
    RuntimeError
        The publication thread could not be started.

    Examples
    --------
    >>> lifecycle.start(lambda: shmem.get("__chain_storage_set"), blockchain_manager.sign, self.P)

    Notes
    -----
    Publication runs on a daemon thread. Its one-second wait is between
    passes, and a slow pass can make the interval longer.
    """
    if self._thread is not None:
      return
    self._cleanup = cleanup
    # Publish refusals through the same logger that receives worker errors.
    self._report = report_error
    self._peer_session = peer_session
    self._confirmed_peers = confirmed_peers
    def run():
      last_error_report = 0
      while not self._stop.wait(1):
        try:
          setter = setter_provider()
          if setter is not None:
            self.publish(setter, signer)
        except Exception:
          if time.time() - last_error_report >= 60:
            report_error("Deployment status publication failed; retrying.")
            last_error_report = time.time()
    self._thread = threading.Thread(target=run, name="deeploy_node_reporter", daemon=True)
    self._thread.start()

  def close(self):
    """Stop observing plugins before their shutdown begins.

    A write already in progress can use its remaining timeout. Pending observations and
    tombstones are kept in the journal.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> journal.close()
    """
    self._stop.set()
    if self._thread is not None:
      with self._observation_lock:
        pass  # Wait for the last plugin observation before BusinessManager stops plugin threads.
      self._thread.join(timeout=3)  # An in-flight CStore wait or cleanup cannot take new observations.
