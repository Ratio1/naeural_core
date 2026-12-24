import hashlib
import json
import os
import time
import weakref

from naeural_core import constants as ct
from naeural_core.business.deployment_lifecycle import OPERATION_KEY, SERVICE_KEY, REPLACEMENT_STARTS
from naeural_core.business.deployment_lifecycle import STATELESS_ABORT_QUERY
from naeural_core.business.deployment_evidence import (
  REVIEWED_TARGET_KEY, WorkerRelinkVerification, coordinator_registered, verify_predecessor, verify_terminal_abort,
)

class ConfigCommandHandlers:
  
  def update_config_stream(self, delta_config_stream, initiator_id, session_id, verbose=1):
    """Apply a pipeline command with the tracked deployment preconditions.

    Parameters
    ----------
    delta_config_stream : dict
      Pipeline payload with transport authentication metadata.
    initiator_id, session_id : str or None
      Initiator and session identifiers from the transport.
    verbose : int, optional
      Emit the usual config success log when positive.

    Returns
    -------
    None
      Applies only admitted config changes or publishes matching lifecycle evidence.

    Examples
    --------
    >>> manager.update_config_stream(payload, initiator, session)  # doctest: +SKIP
    """
    stream_name = delta_config_stream[ct.CONFIG_STREAM.NAME]
    validated_command = delta_config_stream.get(ct.COMMS.COMM_RECV_MESSAGE.K_VALIDATED, False)
    # we pop the sender address and we will use it for initiator and/or modified-by
    sender_addr = delta_config_stream.pop(ct.COMMS.COMM_RECV_MESSAGE.K_SENDER_ADDR, None)
    # now we pop the initiator Id and decide if we should use it or use it as modified-by id
    sender_id = delta_config_stream.pop(ct.CONFIG_STREAM.INITIATOR_ID, None)
    # now just a sanity check
    if sender_id != initiator_id:
      msg = "ERROR: Received initiator inconsistent with the command for pipeline '{}'. Initiator: {} vs Sender: {}".format(
        stream_name, initiator_id, sender_id
      )
      self.P(msg, color='r')
      self._create_notification(
        notif=ct.STATUS_TYPE.STATUS_ABNORMAL_FUNCTIONING, 
        notif_code=ct.NOTIFICATION_CODES.PIPELINE_FAILED,
        initiator_id=initiator_id,
        session_id=session_id,
        stream_name=stream_name,
        msg=msg,
      )
      return
    
    if stream_name.lower() == self.admin_pipeline_name.lower():
      msg = "WARNING: Attempted detected to modify whole administration pipeline. You can only use update_pipeline_instance to modify individual plugins."
      self.P(msg, color='r')
      self._create_notification(
        notif=ct.STATUS_TYPE.STATUS_ABNORMAL_FUNCTIONING, 
        notif_code=ct.NOTIFICATION_CODES.PIPELINE_DCT_CONFIG_FAILED,
        initiator_id=initiator_id,
        session_id=session_id,
        stream_name=stream_name,
        msg=msg,
      )
      return     
    #endif admin pipeline modification is not allowed 
      

    operation = delta_config_stream.get(OPERATION_KEY)
    lifecycle = self.shmem[SERVICE_KEY]
    replace_stopped_attempt = False  # Repair rollback may find the failed attempt's file after a restart.
    if operation is not None and not isinstance(operation, dict):
      return  # A malformed tracked command must never enter the legacy config merge.
    if operation is None and not lifecycle.allows_untracked_update(delta_config_stream, self.dct_config_streams.get(stream_name, {})):
      # Dotted fields and updates without PLUGINS can still override a repaired stream.
      self.P(f"Ignored a legacy UPDATE_CONFIG for repaired Deeploy pipeline {stream_name!r}.", color="y")
      return
    replacement_start = operation is not None and operation.get("action") in REPLACEMENT_STARTS
    abort_query = operation is not None and operation.get("action") == STATELESS_ABORT_QUERY
    binding = operation.get("predecessor") if operation is not None else None
    if not replacement_start and isinstance(binding, dict) and REVIEWED_TARGET_KEY in binding:
      # Only a replacement START can use the proof. Leave other command behavior intact.
      operation = {key: value for key, value in operation.items() if key != "predecessor"}
      delta_config_stream[OPERATION_KEY] = operation
    if replacement_start or abort_query:
      if not validated_command or operation.get("coordinator") != sender_addr:
        self.P("Refused a stateless lifecycle command from an unauthenticated coordinator.", color="y")
        return
    predecessor, relink_until = None, None
    if replacement_start:
      try:
        legacy, predecessor, relink_until, deferred = self._stateless_predecessor(
          lifecycle, delta_config_stream, stream_name, operation, sender_addr,
        )
      except Exception:
        # An unavailable lookup or malformed evidence must leave the previous workload untouched.
        self.P(f"Could not verify historical predecessor evidence for {stream_name!r}.", color="y")
        return
      if deferred:
        return  # The worker can use a matching verification only on a fresh delivery of this command.
    if abort_query or (replacement_start and relink_until is None):
      try:
        if not coordinator_registered(self.owner.bc, sender_addr):
          self.P("Refused a stateless lifecycle command from an unregistered coordinator.", color="y")
          return
      except Exception:
        self.P("Stateless lifecycle coordinator authorization is unavailable.", color="y")
        return  # The coordinator can resend after a temporary registry failure.
    if abort_query:
      try:
        # Authenticate the original, unchanged dispatch outside admission. A query never passes through config update.
        verified_abort = verify_terminal_abort(self.owner.blockchain_manager, operation, stream_name, sender_addr, lifecycle.node_addr)
      except Exception:
        return  # Malformed or unverifiable historical records cannot attest local shutdown.
      if verified_abort:
        with lifecycle.lock:
          lifecycle.recover_stateless_abort(stream_name, operation, sender_addr,
                                            self.dct_config_streams.get(stream_name, {}), self.owner._business_manager)
      return
    if replacement_start:
      try:
        with lifecycle.lock:
          if relink_until is not None:
            expires_at, blockchain, network, worker = relink_until
            if (self.shmem[SERVICE_KEY] is not lifecycle or self.owner.blockchain_manager is not blockchain
                or blockchain.evm_network != network or blockchain.address != worker or lifecycle.node_addr != worker
                or time.monotonic() >= expires_at):
              return  # A proof that expired or changed chain, worker or journal cannot authorize a config write.
          current = self.dct_config_streams.get(stream_name, {})
          if not lifecycle.can_replace_stateless_worker(delta_config_stream, current, predecessor):
            if legacy is not None:
              self.P(f"Refused stateless replacement for {stream_name!r} because its legacy job binding could not be established.", color="y")
              return
            self.P(f"Refused stateless replacement for {stream_name!r} because of its local deployment state.", color="y")
            return
          predecessor_key = lifecycle.key(legacy) if predecessor is not None else None
          if not lifecycle.admit(delta_config_stream, sender_addr, validated_command, predecessor_key=predecessor_key):
            self.P(f"Refused stateless replacement for {stream_name!r} at lifecycle admission.", color="y")
            return
      except (ValueError, TypeError, KeyError, AttributeError):
        # Refuse a malformed config without logging configuration values or changing the local workload.
        self.P(f"Refused invalid stateless replacement configuration for {stream_name!r}.", color="y")
        return
      operation = dict(operation, action="start")  # Reuse the existing supervised plugin restart and reports.
      operation.pop("predecessor", None)  # Historical evidence is command-only and must not enter the saved config.
      delta_config_stream[OPERATION_KEY] = operation
    elif operation is not None:
      if operation.get("action") == "check_volume_capacity_v1":
        if not self.dct_config_streams.get(stream_name):
          # Only the target of an authenticated, already-stopped retirement can answer the read-only probe.
          lifecycle.inspect_volume_capacity(stream_name, operation, sender_addr, validated_command,
                                            getattr(ct, "DEPLOYMENT_VOLUME_PROBE", None), self.log.get_data_folder,
                                            self.owner.bc.sign)
        return
      if operation.get("action") in ("retire", "inspect_worker_v1", "retire_worker_v1"):
        def get_current():
          return self.dct_config_streams.get(stream_name, {})

        def retire_current(current, retire_operation, evidence=None):
          """Admit retirement and remove the matching canonical pipeline.

          Observe local runtime bindings while the caller holds the admission lock.

          Parameters
          ----------
          current, retire_operation : dict
              Canonical stream and the authenticated retirement request.
          evidence : dict, optional
              Verified worker evidence for conditional retirement.

          Returns
          -------
          None

          Examples
          --------
          >>> retire_current(current, operation)  # doctest: +SKIP
          """
          # Check and adopt the same runtime snapshot under the retirement lock.
          manager = self.owner._business_manager
          runtimes = [plugin for plugin in list(manager.current_instances.values())
                      if plugin is not None and plugin.get_stream_id() == stream_name] if manager is not None else []
          if lifecycle.retire(stream_name, current, retire_operation, sender_addr, validated_command,
                              repair_evidence=evidence, runtime_instances=runtimes):
            key = lifecycle.key(retire_operation)
            if lifecycle.records[key]["status"] != "stopped":
              tracked_config = {OPERATION_KEY: retire_operation}
              for plugin in runtimes:
                # Only a retirement that still needs proof should adopt runtime objects.
                lifecycle.attach(tracked_config, plugin.get_signature(), plugin.get_instance_id(), plugin)
                plugin._deployment_operation_key = key
            if current:
              self.delete_config_stream(stream_name, initiator_id, session_id, verbose=verbose)

        if operation["action"] == "retire":
          with lifecycle.lock:
            retire_current(get_current(), operation)
        else:
          # Inspection and a rejected conditional retirement never remove a pipeline.
          lifecycle.check_worker_repair(stream_name, get_current, operation, sender_addr, validated_command,
                                        self.owner.bc, self.owner._business_manager, retire_current)
        return
      if operation.get("action") == "start_repaired_worker_v1":
        occupant = self.dct_config_streams.get(stream_name, {})
        tracked = occupant.get(OPERATION_KEY)
        if occupant and ((not tracked and lifecycle.allowed(occupant))
                         or (tracked and tracked.get("operation_id") != operation.get("operation_id"))):
          return  # A worker reoccupied after the stopped-worker preflight cannot be silently overwritten.
        if tracked and lifecycle.key(tracked) != lifecycle.key(operation):
          # Verify the stopped predecessor before admitting a start that changes the active journal record.
          if (operation["attempt"] != "restore" or tracked["attempt"] != "deploy"
              or not lifecycle.stopped(occupant)):
            return
          replace_stopped_attempt = True
      if operation.get("action") == "stop":
        try:
          with lifecycle.lock:
            current = self.dct_config_streams.get(stream_name, {})
            if lifecycle.admit_stop(delta_config_stream, sender_addr, validated_command, current, self.owner._business_manager):
              current_operation = current.get(OPERATION_KEY)
              # Keep admission through config removal. A delayed STOP cannot remove another attempt.
              if current_operation and lifecycle.key(current_operation) == lifecycle.key(operation):
                self.delete_config_stream(stream_name, initiator_id, session_id, verbose=verbose)
        except (ValueError, TypeError, KeyError, AttributeError):
          self.P(f"Refused invalid deployment stop for {stream_name!r}.", color="y")
        return
      if not lifecycle.admit(delta_config_stream, sender_addr, validated_command):
        return
      if operation["action"] == "start_repaired_worker_v1":
        operation = dict(operation, action="start")  # Runtime, restart and later tracked updates use the usual contract.
        delta_config_stream[OPERATION_KEY] = operation

    is_duplicate = self._check_duplicate_last(
      payload=delta_config_stream,
      payload_type=ct.PAYLOAD_CT.COMMANDS.UPDATE_CONFIG,
      
    )
    if is_duplicate:
      msg = "Received duplicate {} for pipeline {} from {}. In future this will be skipped.".format(
        ct.PAYLOAD_CT.COMMANDS.UPDATE_CONFIG,
        stream_name, initiator_id,
      )
      self.P(msg, color='error')
      self._create_notification(
        notif=ct.STATUS_TYPE.STATUS_ABNORMAL_FUNCTIONING, 
        notif_code=ct.NOTIFICATION_CODES.PIPELINE_FAILED,
        msg=msg, 
        stream_name=stream_name,
        session_id=session_id,
        initiator_id=initiator_id,
        displayed=True,
      )
      # return
    #endif

    config_stream = self.dct_config_streams.get(stream_name, {})
    if replacement_start or replace_stopped_attempt or (operation is not None and operation["action"] == "start" and config_stream and
                                   config_stream.get(OPERATION_KEY) is None and not lifecycle.allowed(config_stream)):
      # A crash after conditional retirement may leave this obsolete file. Build the accepted tracked
      # replacement from its complete input so removed fields and old secret references cannot survive.
      config_stream = {}
    is_new = False
    if len(config_stream) > 0:
      msg = "Received {} command to update for existing pipeline '{}' ({}) from {}:{}".format(
        "VALIDATED" if validated_command else "NON-VALIDATED", 
        stream_name, config_stream.get(ct.CONFIG_STREAM.TYPE),
        initiator_id,
        session_id
      )
    else:
      msg = "Received {} command for new pipeline '{}' from {}:{}".format(
        "VALIDATED" if validated_command else "NON-VALIDATED", 
        stream_name,
        initiator_id,
        session_id
      )
      is_new = True
    #endif
    self.P(msg)
    self._create_notification(
      notif=ct.STATUS_TYPE.STATUS_NORMAL, 
      msg=msg, 
      initiator_id=initiator_id,
      session_id=session_id,
      stream_name=None,
      displayed=True,
    )
    
    if is_new:
      delta_config_stream[ct.CONFIG_STREAM.K_INITIATOR_ADDR] = sender_addr
      delta_config_stream[ct.CONFIG_STREAM.K_INITIATOR_ID] = initiator_id
    else:
      previous_initiator_id = config_stream.get(ct.CONFIG_STREAM.INITIATOR_ID)
      previous_initiator_addr = config_stream.get(ct.CONFIG_STREAM.K_INITIATOR_ADDR)
      if previous_initiator_id != initiator_id or previous_initiator_addr != sender_addr:
        msg = "Received update for '{}' from a different initiator <{}:{}> than original <{}:{}>".format(
          stream_name,           
          initiator_id, sender_addr,
          previous_initiator_id, previous_initiator_addr,          
        )
    #endif
    # now set the modified-by fields
    delta_config_stream[ct.CONFIG_STREAM.K_MODIFIED_BY_ADDR] = sender_addr
    delta_config_stream[ct.CONFIG_STREAM.K_MODIFIED_BY_ID] = initiator_id
    
    config_stream = self._apply_delta_to_config(config_stream, delta_config_stream)
    config_stream = self.keep_good_stream(config_stream)

    if config_stream is not None:
      stream_name = config_stream[ct.CONFIG_STREAM.NAME]
      with lifecycle.lock:
        # A STOP that won after journal admission also fences the pending configuration write.
        if operation is not None and not lifecycle.allowed(config_stream):
          return
        self._save_stream_config(config_stream)
        self.dct_config_streams[stream_name] = config_stream
      
      str_new = "new" if is_new else "existing"
      msg = "Successfully updated {} configuration for pipeline '{}' initiated by '{}'".format(str_new, stream_name, initiator_id)
      if verbose >= 1:
        self.P(msg, color='g')
        
      if session_id is None:
        session_id = self.dct_config_streams[stream_name].get(ct.CONFIG_STREAM.SESSION_ID)
      if initiator_id is None:
        initiator_id = self.dct_config_streams[stream_name].get(ct.CONFIG_STREAM.INITIATOR_ID)
        
      self._create_notification(
        notif=ct.STATUS_TYPE.STATUS_NORMAL, 
        notif_code=ct.NOTIFICATION_CODES.PIPELINE_OK, # if not is_new else None, # REMOVED: always ok to send notif on success
        msg=msg,
        stream_name=stream_name, # this only confirms the config NOT the actual running
        session_id=session_id,
        initiator_id=initiator_id,
        # displayed=verbose >= 1,
      )      
    else:
      if operation is not None:
        lifecycle.fail(delta_config_stream, code="CONFIGURATION_REJECTED")
      self._create_notification(
        notif=ct.STATUS_TYPE.STATUS_ABNORMAL_FUNCTIONING, 
        notif_code=ct.NOTIFICATION_CODES.PIPELINE_FAILED,
        msg=msg,
        stream_name=stream_name, # this only confirms the config NOT the actual running
        session_id=session_id,
        initiator_id=initiator_id,
        # displayed=verbose >= 1,
      )      
    #endif
    return    

  def _stateless_predecessor(self, lifecycle, incoming, name, operation, sender):
    """Prepare signed history and lease current authorization checks when needed.

    Parameters
    ----------
    lifecycle : DeploymentLifecycle
      The worker's current journal service.
    incoming, operation : dict
      Authenticated pipeline and replacement metadata.
    name, sender : str
      Pipeline name and authenticated coordinator.

    Returns
    -------
    tuple
      Legacy row, signed component proof, optional current-chain authorization, and whether to defer.

    Examples
    --------
    >>> legacy, proof, authorization, defer = manager._stateless_predecessor(journal, config, name, operation, sender)  # doctest: +SKIP
    """
    with lifecycle.lock:
      legacy = lifecycle.legacy_replacement_row(name)  # Scope any remote proof to this local journal identity.
      worker = lifecycle.node_addr
      if lifecycle.records.get(lifecycle.key(operation), {}).get("aborted"):
        return legacy, None, None, True  # A scoped STOP already fenced this operation.
    binding = operation.get("predecessor")
    reviewed = isinstance(binding, dict) and REVIEWED_TARGET_KEY in binding
    needs_verifier = isinstance(binding, dict) and "relink" in binding and not reviewed
    predecessor, chain_check = None, None
    blockchain, network = None, None
    if reviewed:
      target = binding[REVIEWED_TARGET_KEY]
      if (operation.get("attempt") != "deploy" or not isinstance(target, dict) or target.get("node_addr") != worker):
        return legacy, None, None, True  # A versioned proof can travel only to its exact deploy receiver.
    if legacy is not None:
      blockchain = self.owner.blockchain_manager
      network = blockchain.evm_network
      canonical = blockchain.node_address_to_eth_address
      changed_key = canonical(legacy["node_addr"]).lower() != canonical(worker).lower()
      needs_verifier = needs_verifier or changed_key
      proof = verify_predecessor(blockchain, binding, incoming, legacy, worker) if binding is not None else None
      if proof is not None:
        components, chain_check = proof
        predecessor = (legacy, components)
      if (changed_key or reviewed) and chain_check is None:
        return legacy, None, None, True  # A rekeyed row needs valid reviewed or legacy locator evidence.
    if not needs_verifier:
      return legacy, predecessor, None, False  # Direct, clean and already-bound reviewed starts use ordinary registry auth.

    # Confirm the current occupant before leasing RPC work. The command handler rechecks under the same lock at admission.
    with lifecycle.lock:
      current = self.dct_config_streams.get(name, {})
      if not lifecycle.can_replace_stateless_worker(incoming, current, predecessor):
        return legacy, None, None, True
    if blockchain is None:
      blockchain = self.owner.blockchain_manager
      network = blockchain.evm_network
    if self.owner.blockchain_manager is not blockchain or blockchain.address != worker or blockchain.evm_network != network:
      return legacy, None, None, True  # The configured signing key must own this worker's lifecycle journal.
    # Transport session and inner command timestamps can change on each authenticated resend.
    command = {key: value for key, value in incoming.items()
               if key not in (ct.PAYLOAD_DATA.SESSION_ID, ct.PAYLOAD_DATA.TIME)}
    if reviewed:
      # Archive locators can arrive after reviewed verification has already started.
      stable_binding = {key: value for key, value in binding.items() if key not in ("node_addr", "relink")}
      command[OPERATION_KEY] = dict(operation, predecessor=stable_binding)
    digest = hashlib.sha256(json.dumps(command, sort_keys=True, separators=(",", ":")).encode()).digest()
    scope = (weakref.ref(lifecycle), weakref.ref(blockchain), network, worker, sender,
             lifecycle.key(legacy) if legacy else None, tuple(legacy.values()) if legacy else (), digest)
    if not hasattr(self, "_relink_verification"):
      self._relink_verification = WorkerRelinkVerification()  # The serialized command path owns this lazy state.
    if reviewed:
      expires_at = self._relink_verification.take(scope, blockchain, self.owner.bc, sender, network, worker,
                                                   relink=None, reviewed_target=chain_check)
    else:
      expires_at = self._relink_verification.take(scope, blockchain, self.owner.bc, sender, network, worker, chain_check)
    if expires_at is None:
      return legacy, None, None, True
    return legacy, predecessor, (expires_at, blockchain, network, worker), False
  

  def update_pipeline_instance(self, dct_config_data, initiator_id, session_id):
    pipeline_name = dct_config_data.get(ct.PAYLOAD_DATA.NAME)
    signature = dct_config_data.get(ct.PLUGIN_INFO.SIGNATURE)
    instance_id = dct_config_data.get(ct.PLUGIN_INFO.INSTANCE_ID)
    instance_update = dct_config_data.get(ct.PAYLOAD_DATA.INSTANCE_CONFIG)
    validated_command = dct_config_data.get(ct.COMMS.COMM_RECV_MESSAGE.K_VALIDATED, False)
    sender_addr = dct_config_data.get(ct.COMMS.COMM_RECV_MESSAGE.K_SENDER_ADDR, None)
    if not (isinstance(instance_update, dict) and len(instance_update) > 0):
      instance_update = None
    incomplete_request = pipeline_name is None or signature is None or instance_id is None or instance_update is None
    non_existant_stream = pipeline_name is not None and pipeline_name not in self.dct_config_streams
    notif_code = None
    notif = None
    if incomplete_request or non_existant_stream:
      msg = "Received invalid '{}' command for {}:{}:{}. Incomplete request: {}, Non existant stream: {}".format(
        ct.PAYLOAD_CT.COMMANDS.UPDATE_PIPELINE_INSTANCE,
        pipeline_name, signature, instance_id,
        incomplete_request, non_existant_stream,
      )
      notif = ct.STATUS_TYPE.STATUS_EXCEPTION
      notif_code=ct.NOTIFICATION_CODES.PIPELINE_FAILED
      info = "Command should contain NAME, SIGNATURE, INSTANCE_ID as well as INSTANCE_CONFIG 'delta' object and MUST address a existing pipeline. Full received command: {}".format(dct_config_data)
    else:
      lifecycle = self.shmem.get(SERVICE_KEY)
      # Single and batched deltas address the current instance without a deployment revision.
      if lifecycle is not None and not lifecycle.allows_instance_update(self.dct_config_streams[pipeline_name]):
        self.P(f"Ignored UPDATE_PIPELINE_INSTANCE for inactive Deeploy pipeline {pipeline_name!r}.", color="y")
        return None

      if session_id is None:
        session_id = self.dct_config_streams[pipeline_name].get(ct.PAYLOAD_DATA.SESSION_ID)
      else:
        self.dct_config_streams[pipeline_name][ct.PAYLOAD_DATA.SESSION_ID] = session_id

      if initiator_id is None:
        initiator_id = self.dct_config_streams[pipeline_name].get(ct.PAYLOAD_DATA.INITIATOR_ID)    
      else:
        # update modified-by fields
        self.dct_config_streams[pipeline_name][ct.CONFIG_STREAM.K_MODIFIED_BY_ID] = initiator_id
      #endif
      self.dct_config_streams[pipeline_name][ct.CONFIG_STREAM.K_MODIFIED_BY_ADDR] = sender_addr
        
        
      instance_config = self._get_plugin_instance(
        stream_name=pipeline_name, signature=signature, instance_id=instance_id
      )
      if instance_config is not None:
        # the actual update
        instance_config = self._apply_delta_to_config(instance_config, instance_update, ignore_fields=[ct.PLUGIN_INFO.INSTANCE_ID])
        # end update
        self._save_stream_config(self.dct_config_streams[pipeline_name])
        notif = ct.STATUS_TYPE.STATUS_NORMAL
        notif_code=ct.NOTIFICATION_CODES.PIPELINE_OK
        msg = "Successfully updated with {} command {}:{}:{}".format(
          "VALIDATED" if validated_command else "NON-VALIDATED (sign/hash issue)", instance_id, pipeline_name, signature
        )
        info = ""
      else:
        msg = "Cannot find instance '{}' in pipeline/plugin <{}:{}>".format(instance_id, pipeline_name, signature)
        info = "Full command: {}".format(dct_config_data)
        notif = ct.STATUS_TYPE.STATUS_EXCEPTION
        notif_code=ct.NOTIFICATION_CODES.PIPELINE_FAILED
      #endif success or not
    #endif good request or not
    
    self.P(msg + ". " + info, color='r' if notif == ct.STATUS_TYPE.STATUS_EXCEPTION else 'g')
    self._create_notification(
      notif=notif, 
      notif_code=notif_code,
      msg=msg,
      info=info,
      stream_name=pipeline_name,
      signature=signature,
      instance_id=instance_id,
      session_id=session_id,
      initiator_id=initiator_id,
      displayed=True,
    )
    if notif == ct.STATUS_TYPE.STATUS_EXCEPTION:
      return None
    else:
      return (pipeline_name, signature, instance_id)
    
    


  def batch_update_pipeline_instance(self, lst_configs, initiator_id, session_id):
    """
    Will update a list of pipelines. Each pipeline is updated with `update_pipeline_instance`
    

    Parameters
    ----------
    lst_configs : list
        the list of dicts
        
    Example
    -------
    
    ```json
    {
      "ACTION"  : "BATCH_UPDATE_PIPELINE_INSTANCE",
      "PAYLOAD" : [
        {
          "NAME"            : "test_for_batch_1",
          "SIGNATURE"       : "REST_CUSTOM_EXEC_01",
          "INSTANCE_ID"     : "RECE01_DFLT",
          "INSTANCE_CONFIG" : {
            "key11" : "value100",
            "key12" : "value200"
          }
        },
        {
          "NAME"            : "test_for_batch_2",
          "SIGNATURE"       : "REST_CUSTOM_EXEC_01",
          "INSTANCE_ID"     : "RECE01_DFLT",
          "INSTANCE_CONFIG" : {
            "key21" : "value1",
            "key22" : "value2"
          }
        }
      ]
    }
    ```
    
    TODO: must retrieve the address and pass it to each update_pipeline_instance call
    
    """
    results = []
    if not (isinstance(lst_configs, list) and len(lst_configs) >=1):
      msg = "Received invalid '{}' command. Command should contain a list of pipeline updates".format(
        ct.PAYLOAD_CT.COMMANDS.BATCH_UPDATE_PIPELINE_INSTANCE,
      )
      notif = ct.STATUS_TYPE.STATUS_EXCEPTION
      info = "Full received payload: {}".format(lst_configs)
    else:
      instances = [
        "  - {}:{}:{}".format(x.get(ct.PAYLOAD_DATA.NAME), x.get(ct.PLUGIN_INFO.SIGNATURE), x.get(ct.PLUGIN_INFO.INSTANCE_ID)) 
        for x in lst_configs
      ]
      self.P("Updating {} pipelines:\n{}".format(len(lst_configs), len(instances))) # TODO: delete 2nd len after testing
      for dct_config in lst_configs:
        res = self.update_pipeline_instance(
          dct_config, 
          session_id=session_id, initiator_id=initiator_id,
        )
        if res is not None:
          results.append(res)
      #endfor
      msg = "Successfully updated {} pipelines with `batch_update_pipeline_instance`".format(len(results))
      info = " Pipelines:\n  - " +"\n  - ".join([
        str(res)
        for res in results
      ])
      notif = ct.STATUS_TYPE.STATUS_NORMAL
    #endif valid command
    
    self.P(msg + ". " + info, color='r' if notif == ct.STATUS_TYPE.STATUS_EXCEPTION else 'g')
    self._create_notification(
      notif=notif, 
      msg=msg,
      info=info,
      displayed=True,
      BATCH_UPDATE_PIPELINE_INSTANCE=results,
      initiator_id=initiator_id,
      session_id=session_id,
    )
    return
  
  
  
  def pipeline_command(self, dct_config_data, initiator_id, session_id, **kwargs):
    pipeline_name = dct_config_data.get(ct.CONFIG_STREAM.NAME) 
    command = dct_config_data.get(ct.CONFIG_STREAM.PIPELINE_COMMAND)
    sender_addr = dct_config_data.get(ct.COMMS.COMM_RECV_MESSAGE.K_SENDER_ADDR, None)
    info = ""
    if pipeline_name not in self.dct_config_streams:
      msg = "Received invalid data '{}...' for commanding pipeline '{}'. Pipeline does not exist".format(
        str(dct_config_data)[:10], pipeline_name
      )
      notif = ct.STATUS_TYPE.STATUS_EXCEPTION
    else:      
      dct_pipeline = self.dct_config_streams[pipeline_name]
      
      if session_id is None: 
        session_id = dct_pipeline.get(ct.PAYLOAD_DATA.SESSION_ID)
        
      if initiator_id is None:
        initiator_id = dct_pipeline.get(ct.PAYLOAD_DATA.INITIATOR_ID)    
      else:
        # update modified-by fields
        dct_pipeline[ct.CONFIG_STREAM.K_MODIFIED_BY_ID] = initiator_id
        dct_pipeline[ct.CONFIG_STREAM.K_MODIFIED_BY_ADDR] = sender_addr
      #endif  
      
        
      dct_pipeline[ct.CONFIG_STREAM.PIPELINE_COMMAND] = command
      notif = ct.STATUS_TYPE.STATUS_NORMAL      
      self._save_stream_config(dct_pipeline) # save with null command
      msg = "Prepared pipeline command for pipeline '{}'".format(pipeline_name)
    #endif pipeline exists or not

    self.P(msg + ". " + info, color='r' if notif == ct.STATUS_TYPE.STATUS_EXCEPTION else 'g')
    self._create_notification(
      notif=notif, 
      msg=msg,
      info=info,
      stream_name=pipeline_name,
      session_id=session_id,
      initiator_id=initiator_id,
      displayed=True,
    )
    return     
  
  
  def delete_config_stream(self, stream_name, initiator_id, session_id, verbose=1):
    if stream_name not in self.dct_config_streams:
      msg = "Attempted to delete pipeline '{}' that does not exist. Current pipelines: {}".format(
        stream_name, list(self.dct_config_streams.keys())
      )
      self.P(msg, color='r')
      self._create_notification(
        notif=ct.STATUS_TYPE.STATUS_ABNORMAL_FUNCTIONING, 
        msg=msg,
        stream_name=stream_name,
        displayed=True,
      )
      return
    elif stream_name.lower() == self.admin_pipeline_name.lower():
      msg = "WARNING: Attempted detected to delete administration pipeline"
      self.P(msg, color='r')
      self._create_notification(
        notif=ct.STATUS_TYPE.STATUS_NORMAL, 
        notif_code=ct.NOTIFICATION_CODES.PIPELINE_ARCHIVE_FAILED,
        msg=msg,
      )
      return      
    #endif
    if session_id is None:
      session_id = self.dct_config_streams[stream_name].get(ct.PAYLOAD_DATA.SESSION_ID)
    if initiator_id is None:
      initiator_id = self.dct_config_streams[stream_name].get(ct.PAYLOAD_DATA.INITIATOR_ID)

    self._delete_stream_config(stream_name)
    self.dct_config_streams.pop(stream_name)
    
    msg = "Successfully deleted pipeline {}".format(stream_name)    
    if verbose >= 1:
      self.P(msg, color='g')
    
    self._create_notification(
      notif=ct.STATUS_TYPE.STATUS_NORMAL, 
      msg=msg,
      stream_name=stream_name,
      session_id=session_id,
      initiator_id=initiator_id,
      displayed=verbose >= 1,
    )
    #endif
    return
  

  def archive_single_stream(self, stream_name, initiator_id, session_id, verbose=1):    
    if not isinstance(stream_name, str):
      msg = "Attempt to archive a pipeline with no/wrong pipeline name/information: {}.".format(stream_name)
      self.P(msg, color='r')
      self._create_notification(
        notif=ct.STATUS_TYPE.STATUS_ABNORMAL_FUNCTIONING, 
        notif_code=ct.NOTIFICATION_CODES.PIPELINE_ARCHIVE_FAILED,
        session_id=session_id,
        initiator_id=initiator_id,
        msg=msg, 
        stream_name=stream_name,
        ct=ct,
        displayed=True
      )      
      return
    elif stream_name not in self.dct_config_streams:
      msg = "Attempted to archive pipeline '{}' that does not exist. Current pipelines: {}".format(
        stream_name, list(self.dct_config_streams.keys())
      )
      self.P(msg, color='r')
      self._create_notification(
        notif=ct.STATUS_TYPE.STATUS_ABNORMAL_FUNCTIONING, 
        notif_code=ct.NOTIFICATION_CODES.PIPELINE_ARCHIVE_FAILED,
        session_id=session_id,
        initiator_id=initiator_id,
        msg=msg,
        stream_name=stream_name,
        ct=ct,
        displayed=True,        
      )
      return
    elif stream_name.lower() == self.admin_pipeline_name.lower():
      msg = "WARNING: Attempted detected to archive administration pipeline"
      self.P(msg, color='r')
      self._create_notification(
        notif=ct.STATUS_TYPE.STATUS_NORMAL, 
        notif_code=ct.NOTIFICATION_CODES.PIPELINE_ARCHIVE_FAILED,
        session_id=session_id,
        initiator_id=initiator_id,
        msg=msg,
      )
      return      

    #endif bad stuff
    if session_id is None:
      session_id = self.dct_config_streams[stream_name].get(ct.PAYLOAD_DATA.SESSION_ID)
    if initiator_id is None:
      initiator_id = self.dct_config_streams[stream_name].get(ct.PAYLOAD_DATA.INITIATOR_ID)
    
    self.P("Archiving pipeline '{}' from '{}', sessid: {}...".format(stream_name, initiator_id, session_id))

    self._save_stream_config(
      self.dct_config_streams[stream_name],
      subfolder_path=os.path.join(self._folder_streams_configs, 'archived_streams'),
      prefix_fn=self.log.now_str(nice_print=False, short=True)
    )

    self.delete_config_stream(
      stream_name=stream_name, 
      session_id=session_id, initiator_id=initiator_id,
      verbose=0,
    )

    msg = "Successfully archived (and deleted) pipeline '{}' (currently {} active pipelines)".format(stream_name, len(self.dct_config_streams))
    self.P(msg)
      
    self._create_notification(
      notif=ct.STATUS_TYPE.STATUS_NORMAL, 
      notif_code=ct.NOTIFICATION_CODES.PIPELINE_ARCHIVE_OK,
      msg=msg,
      stream_name=stream_name,
      session_id=session_id,
      initiator_id=initiator_id,
      ct=ct,
      displayed=True,
    )
    return

  

  
  def archive_streams(self, stream_names, initiator_id, session_id):
    for stream_name in stream_names:
      self.archive_single_stream(stream_name, initiator_id=initiator_id, session_id=session_id)
    return

  
  def archive_all_streams(self, initiator_id, session_id):
    lst_streams = list(self.dct_config_streams.keys())
    self.P("Proceeding to ARCHIVING of {}".format(lst_streams))
    self.archive_streams(lst_streams, initiator_id=initiator_id, session_id=session_id)
    return


  def delete_streams(self, stream_names, initiator_id, session_id):
    for stream_name in stream_names:
      self.delete_config_stream(stream_name, initiator_id=initiator_id, session_id=session_id)
    return

  
  def delete_all_streams(self, initiator_id, session_id):
    lst_streams = list(self.dct_config_streams.keys())
    self.P("Proceeding to DELETION of {}".format(lst_streams))
    self.delete_streams(lst_streams, initiator_id=initiator_id, session_id=session_id)
    return
