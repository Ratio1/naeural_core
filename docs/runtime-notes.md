# Runtime notes

Non-obvious behavior and contracts that are easy to break, grouped by subsystem. Read the section
for the area you change. Keep each entry current: edit or delete it when the code changes, and put
long contracts in a dedicated doc linked from here.

Dedicated docs: [CStore](CSTORE.md), [Deeploy node lifecycle](DEEPLOY_NODE_LIFECYCLE.md),
[serving SHM lifecycle](20261014_serving_shm_lifecycle.md),
[SHM diagnostics](20261014_shm_diagnostics.md), [BusinessManager](business_manager.md).

## Main loop and offline behavior

- Data delivery from capture to plugins runs every main-loop pass regardless of comm health.
  Comm failure stops the orchestrator only when `WORK_OFFLINE` is false, after
  `_nr_conn_retry_iters` exceeds `CONN_MAX_RETRY_ITERS`; comm threads sleep
  `CONNECTION_FAIL_SLEEP_TIME` between retries, so the stop is delayed (`main/orchestrator.py`,
  `comm/base/base_comm_thread.py`).
- Business plugin instantiation runs inside the main loop (`BusinessManager._check_instances`):
  heavy imports, config validation and code safety checks show up as main-loop stalls.
- Node-oracle refresh reads the blockchain on a background thread and applies whitelist additions
  on the main loop. `get_oracles(wait_interval=0)` answers from NetMon/epoch history, so a brand-new
  node may need several passes.
- `entrypoint.py` installs additional packages into `_bin/<cache_tag>` per interpreter, with an
  `install_manifest.json`; the cache rebuilds when the runtime or the package list changes.

## Comms

- Send buffers hold `ct.COMM_SEND_BUFFER` messages. The command/control buffer rejects the newest
  message when full; the others are deques that drop the oldest. While disconnected, one popped
  message is held for retry. Delivery is best effort, not durable.
- Naming is misleading: `CommunicationManager.maybe_process_incoming()` drains the `HEARTBEATS`
  communicator, while the `COMMANDCONTROL` thread consumes its own receive path and also registers
  heartbeats.
- Legacy crossed receive layouts may keep DEFAULT's passive CONFIG copy. Resolve the command
  consumer before applying receive policy, drain only `HEARTBEATS`/`L_HEARTBEATS`, and do not rewrite
  configured paths or add subscriptions. MQTT installs the passive post-message hook only for
  DEFAULT, not `L_DEFAULT`.
- Existing policy booleans go through `Logger.str_to_bool` and warn once per key on unrecognized
  strings; QoS keeps int-plus-range coercion. New heartbeat worker/auth settings use strict guards.
  Run `test_comm_legacy_compatibility.py` with the comm policy/ingress tests when touching these.
- Command authorization uses only the envelope `EE_SENDER` whose key verified the signature. The
  encrypted body contributes only `ACTION` and `PAYLOAD`, and unsigned or invalid commands pass only
  through `whitelist_commands.json`. Nodes are always secured (`node_is_secured`); the `SECURED`
  startup value is honored only on VPN deployments (`EE_VPN_IMPL`). See
  `test_command_sender_authorization.py`.
- `authorized_addrs` is emptied on every startup, before dAuth, except on VPN deployments and
  seed nodes (`node_keeps_authorized_addrs`); dAuth and the oracle refresh repopulate it, and the
  startup log lists the dropped entries. See `test_authorized_addrs_reset.py`.
- `IN_KB` is measured when `_recv_buff` is drained in `get_message()`, not on MQTT arrival, so broker
  ingress and app consumption pressure look the same.
- Broker failover: `CommunicationManager` copies dAuth's `EE_MQTT_HOSTS` into runtime `HOSTS` only
  when `HOST` equals `EE_MQTT_HOST`; an explicit `HOSTS` (including `[]`) wins. The SDK `MQTTWrapper`
  does the failover, so deploy SDK updates first. Verify with `test_comm_heartbeat_policy.py`.
- Addressed payloads fan out only when the payload channel has an addressed topic template
  (`TARGETED_TOPIC` or a templated `TOPIC`); otherwise core and SDK send one broadcast.
  `EE_DISABLE_ADDRESSED_PAYLOAD_SUBS` and `EE_DISABLE_ADDRESSED_PAYLOAD_SENDS` turn off addressed
  receive and send for rollout or rollback.
- `EE_HEARTBEAT_TARGETED_MIRROR_ENABLED=true` also publishes each signed heartbeat to the node's
  `CTRL_CHANNEL.TARGETED_TOPIC`; without a targeted topic it falls back to the global publish.
- Routing fields (`STREAM_NAME`, `SIGNATURE`, `INSTANCE_ID`, `SESSION_ID`, initiator/modifier
  addresses) must stay top-level in payloads: the comm layer reads them before packaging, so they
  cannot move into `ENCODED_DATA`.

### MQTT receive progress

With a diagnostics-capable SDK, inspect `COMM_STATS[communicator].MQTT_RECEIVE` in the node's
heartbeat. Look for `channel` equal to `CTRL_CHANNEL` when investigating missing peer heartbeats.
In the legacy crossed layout, that receive channel belongs to `COMMANDCONTROL`.

| Stage | Fields to inspect |
| --- | --- |
| Broker connection | `connection_state` reflects CONNACK. `broker_slot` is the candidate's position in the configured list. `reconnect_count` counts successful connections after the first. |
| Broker subscription | `subscription_state` reflects SUBACK. The legacy `RCV` flag can already be true after local request acceptance. |
| MQTT delivery | `received_count` and `first_received_at` / `last_received_at` describe the current connection. Timestamps are UTC Unix seconds. `receive_age_seconds` is elapsed time, `received_total` spans the communicator's lifetime, and `delivery_silent` flags confirmed periodic receivers that have gone quiet. |
| Consumer processing | `processed_count` spans the communicator's lifetime. On CTRL, `processing_stage` is `netmon_commit` and counts NetMon registration calls that return normally after ingress checks, the same outcome as `HEARTBEAT_INGRESS.processor.committed`. For command and other generic consumers, `consumer_json` counts nonduplicate decoded objects returned to a consumer, before any command authorization or plugin execution. A passive copy without a consumer remains at zero. A disabled receiver has no processing stage. |

`last_failure_reason` records the most recent diagnostic failure. Central broadcast CTRL receivers
expect periodic delivery. Local routes, targeted-only CTRL, event-driven channels and policy-disabled
receivers only report their observed activity. Processing may drain items queued before reconnect,
so use the current connection's delivery counter to check new broker delivery. Use NetMon's peer
freshness to check whether the peer's cache advanced. NetMon can skip writing a heartbeat with a
duplicate timestamp, and epoch accounting can filter observations separately, even when the registration
call returns normally. Older SDKs continue to supply the legacy status fields. The sanitized SDK
transport events and additive `MQTT_RECEIVE` object require both updates.

## Heartbeats and ingress

- Heartbeats carry `ACTIVE_PLUGINS` and `CONFIG_STREAMS` unless `EE_HB_CONTAINS_ACTIVE_PLUGINS` /
  `EE_HB_CONTAINS_PIPELINES` are false; these usually travel inside compressed `ENCODED_DATA`.
  `HEARTBEAT_TIMERS=false` omits only timers and logs.
- Remote heartbeat ingress (`comm/heartbeat_ingress.py`) uses one bounded reject-newest queue,
  parallel raw-envelope signature checks, and one ordered owner for decode, identity, dedup,
  NetMon and epoch commits. `HEARTBEAT_AUTH_MODE` is `off`/`shadow`/`enforce`;
  `HEARTBEAT_INGRESS_WORKER_ENABLED=false` restores the legacy loop. The queue is in memory, not a WAL.
- Identity validation must inspect compressed data that formatter decoding newly exposes or
  replaces (including Aixp1 `DATA.ENCODED_DATA`) before NetMon/epoch commit.
- Signature canonicalization counters stay in memory and flush after the worker drains; shutdown
  joins with a timeout, so final counters are best effort.
- CommandControl snapshots commands at queue admission and again before preparation, so retries
  resend the exact source. Admission rejects the newest command when full; no retry, TTL or
  idempotency guarantee exists beyond transport handoff.
- `register_local_heartbeat` receives the node's own heartbeat before the comm layer adds
  `EE_TIMESTAMP`/`EE_TIMEZONE`; local epoch paths canonicalize `CURRENT_TIME` with the logger offset.

## NetMon and epochs

- A regular worker receiving authorized `NET_MON_01` summaries resolves registered oracle addresses on the normal
  15-minute refresh. It derives the Ethereum identity from the reported public key and requires fresh observations
  and the registry conversion threshold. Direct-heartbeat oracles retain epoch-based resolution. A registry or
  summary gap preserves existing allowed senders. Summary observations never populate heartbeat or epoch history.

- NetMon keeps each node's newest heartbeat complete and reduces older ones to `HISTORY_HB_KEYS`
  in `main/net_mon.py`. A field missing from that tuple exists only in the newest heartbeat, so a
  new field read from history must be added there. Nodes silent for over 24 hours keep one
  heartbeat, trimmed on load and before each save.
- Stored heartbeats cannot be signature-verified: signatures cover the raw envelope with
  `ENCODED_DATA`, which NetMon decodes and discards. Signatures are checked on arrival only.
- `EpochsManager.get_node_epochs` fills missing epochs up to the current one, mutating cached maps;
  repeated calls cost O(nodes × epochs). Local per-epoch availability is stored in `LOCAL_EPOCHS`.
- `EpochsManager.maybe_update_cached_data` refreshes only dirty epoch history; use
  `get_full_node_state()` for full debug state so heartbeat registration does not wait on copies.
- `save_status` keeps detached per-epoch caches of `SYNC_SIGNATURES`, `SYNC_AGREEMENT_CID` and
  `SYNC_SIGNATURES_CID`, refreshing only dirty epochs before saving.
- The supervisor NetMon loop publishes completed statistics generations. Use
  `get_cached_stats(node_addrs=...)` to read a detached view during a rebuild.
  A node-local status or metadata read failure omits the affected row. The next
  successful read restores it. Offline alerts use independent last-seen evidence.
  Earlier summary observations retain their original freshness deadline. An
  omitted row contributes no resource totals or fresh placement information.
  Cold reads carry an error until the first generation, and a failure of the
  whole rebuild retains the preceding generation.
  `get_stats(force_refresh=True)` still requests a rebuild.
- `EpochsManager.data` and `full_data` provide detached diagnostic snapshots.
  Use `get_node_list()` for addresses and `get_full_node_state(addr)` for one node.
  Closing an epoch transfers its timestamp set and allocates a fresh current record.
- NetMon's pipeline cache is refreshed by `NET_CONFIG_MONITOR` payloads, not only by heartbeats.

## Plugins and business manager

- `TRACKING_HISTORY_MAX_ENTRIES=0` preserves unlimited retired linear-track
  history. A positive non-boolean integer caps entries per class tracker in
  retirement order, without changing active tracks or IDs. It is read at tracker
  construction; config updates do not retune existing trackers. This is not a
  byte cap, TTL or minimum history horizon, and external references can retain
  evicted objects. Eviction is irreversible: audit late orientation/line-crossing
  and drawing consumers before enabling, since some index missing history and
  can raise `IndexError`. No fleet default or consumer behavior is changed.
  Non-CV consumers with older schemas keep unlimited history when the option is
  absent, including after another instance has created its class-level getter;
  an explicitly supplied invalid value is not treated as omission.
  Run `python -m unittest naeural_core.business.test_framework.test_tracker_history_retention`
  in the controlled E2 image with the candidate wheel and real runtime imports.
- Linear centroid tracking computes row priority and nearest-column indices
  once per assignment update. Its distance matrix does not change inside the
  greedy loop, so repeated full-matrix argmin reductions add no information.
  Preserve first-column ties, used-column conflicts, thresholds, recovery and
  per-call freshness; this is not a different assignment algorithm or cache.
  In the controlled E2 image, run
  `python -m unittest naeural_core.utils.test_centroid_object_tracker_assignment`.
  It uses real runtime imports and includes the existing six recovery cases
  without executing their standalone stub loader.
- Tracker metadata matching builds an ordered rectangle index during the first
  detection's original scan and reuses it only within that call. Flat-four
  numeric track rectangles with warning-free int32 casts use the fast path for
  batches larger than two. Tiny batches and unusual shapes/dtypes retain the
  legacy scan and broadcasting/cast behavior.
  Duplicate rectangles preserve all matches in order, lazy metadata reads and
  partial writes on failure. This does not change track assignment or IDs.
  In the controlled E2 image, run
  `python -m unittest naeural_core.business.test_framework.test_tracker_result_matching`
  against the installed candidate core package with its real runtime imports.
  Keep `python naeural_core/utils/test_centroid_object_tracker_recovery.py` as
  supplemental linear-recovery coverage; its import stubs are not image acceptance.
- `ct.PLUGIN_SEARCH.BLOCKED_BIZ_PLUGINS` (remote code execution plugins) are never instantiated, on
  any network, even from saved pipeline configs. Deeploy operations that include them fail with
  `CONFIGURATION_REJECTED`.
- Irregular-zone filtering reuses the target Polygon/LineString only within a
  multi-box call containing plain builtin numeric TLBR coordinates. Polygon
  boxes, NumPy/custom inputs and effectful subclasses retain the scalar path:
  closing a four-point polygon can mutate an aliased target. Empty batches do
  not inspect target geometry, open targets remain lines, and no target cache
  survives a call. In the controlled E2 image, run
  `python3 -m unittest naeural_core.business.test_framework.test_irregular_target_reuse`
  against the installed candidate wheel and real NumPy/Shapely dependencies.
- Plugin lookup walks the filesystem and runs code safety checks on first use per signature
  (SDK `_PluginsManagerMixin._get_plugin_by_name`). `Manager.plugin_locations_cache` keeps results,
  including failures, for the process lifetime, so new or changed plugin files need a restart.
- `BM_CACHE_CONFIG_HANDLERS` and `BM_CACHE_VALIDATORS` live in the shared `_ConfigHandlerMixin` and
  affect business, comm, capture and serving plugins alike.
- When any business plugin queue overflows, CaptureManager stops acquisition for all DCTs; IoT
  listeners then stop draining and the network receive deque can drop messages.
- `BasePluginExecutor.add_inputs` records overflow with counters only, logged at most once a minute.
  Never run recursive memory scans on the delivery thread. Run `test_plugin_queue_overflow.py` and
  `test_plugin_memory_scan.py` for this path.
- Plugin memory diagnostics must exclude base-owned shared references
  (`_BasePluginExecutor__global_shmem`, the `plugins_shared_mem` facade). GiB-scale checks are
  opt-in; see `business/test_framework/plugin_memory_testbed/README.md`.
- `NETWORK_ROUTE_BY_HANDLER` filters inputs for every plugin instance; loopback payloads without
  `EE_PAYLOAD_PATH` are dropped when it is on.
- `PER_NODE_CONFIG` is materialized before config validation, so per-node `AI_ENGINE` and serving
  parameters apply before serving starts.
- Plugins get `BCWrapper`, not the raw SDK engine: forward every new blockchain method or
  verification option in `utils/plugins_base/bc_wrapper.py` and test it with
  `test_bc_wrapper_dauth`.
- `GeneralPayload` copies capture metadata into `_C_*` fields and adds `_P_*` fields to every
  payload, so capture metadata growth increases wire size.
- `ADMIN_PIPELINE_ASYNC_DISPATCH` is on by default: `admin_pipeline` capture and dispatch run on
  their own lanes, primed before serving warmup, controlled by `ADMIN_PIPELINE_DISPATCH_POLL_SECONDS`,
  `ADMIN_PIPELINE_QUEUE_MAXLEN` and `ADMIN_PIPELINE_STALL_WARNING_SECONDS`. The collection lane starts
  before the admin bootstrap and takes no input from the capture while the business manager knows no
  admin instance: what arrives while the admin plugins are created waits in the capture, where it was
  taken and routed to no plugin before.
- FastAPI web apps: `get_request_client_ip()` is uvicorn's `request.client.host`, which follows
  `X-Forwarded-For` only for connections from `FORWARDED_ALLOW_IPS` (default `127.0.0.1`). Tunnel
  agents must reach the app on 127.0.0.1, or the value is the agent's address. Never trust `*` on
  a reachable port: callers could then choose the address that gets logged.
- `FastApiWebAppPlugin.PRIVATE_INFERENCE_REDACTED_EXCEPTIONS` signals support for generic exception
  redaction. The base `_is_private_inference()` hook returns `False`. Inference plugins override
  the hook with the effective local instance policy. Only a literal `False` allows detailed
  diagnostics. A failed policy lookup or another return value uses private handling.
- Exceptions raised by a private endpoint or its postponed solver get a fixed log line and
  HTTP 500 with `Internal server error.` in the existing response envelope. A request to an
  unregistered plugin endpoint gets HTTP 404 with `Not found.`. FastAPI continues to handle
  unknown HTTP routes.
- To migrate a private inference client, pause submissions and drain queued and in-flight work.
  Update both Core and Edge, then configure the inference instance with `PRIVATE_INFERENCE` set
  to `true`. Resume requests only after the Edge health response reports
  `private_inference_profile` equal to `1` and `serving_ready` equal to `true`.
- Heavy ops keep `send_mail` and `send_sms` enabled even when `HEAVY_OPS_CONFIG.ACTIVE_COMM_ASYNC`
  is overridden; `DISABLE_DEFAULT_SEND_MAIL` / `DISABLE_DEFAULT_SEND_SMS` opt out.

## Pipeline config and secrets

- Private dAuth startup credentials are enabled by the matching Edge issuer and
  admin tunnel mappings. The node captures the ten stock credentials from local
  provisioning before loading startup config and replaces that bootstrap set with
  each accepted reply. An omitted Git update grant can use the configured local
  token. Transient request failures keep the last accepted snapshot. A verified
  revocation clears credentials bound to the old key before rotation. An older
  Edge build continues to use its existing environment readers.
- The saved MQTT, updater and admin tunnel config retains credential references.
  Stock MQTT transports and embedded SDK sessions resolve the password after
  selecting their broker settings. The signed password and fallback hosts belong
  to the assigned account and endpoint. For a custom broker, set its host, port,
  user and TLS settings, and point `PASS` to a separate deployment secret such as
  `$EE_CUSTOM_MQTT_PASSWORD`. Provide `HOSTS` explicitly when that custom broker
  has its own fallback endpoints. The managed tunnel writes
  the token through its existing stdin pipe. A serving worker receives only its
  two R1FS grant inputs across spawn when it initializes a local engine. The
  manager preserves the serving extension constructor contract and drops its
  temporary credential copy after spawn. Kubo still owns its protected
  `swarm.key` file. No change to the signed grants is needed during a mixed rollout.
- After rotation, a process-local fingerprint can recognize a retired credential
  embedded in ordinary environment values or diagnostic text. The fingerprint
  has no authorization or re-serving role. The redactors preserve independently
  safe `PATH` and `HOME` defaults when short credentials overlap path components.
- Pipelines in ConfigManager, `_current_dct_config_streams`, persistence and `get_pipelines_view`
  are canonical and redacted. Only BusinessManager receives `_runtime_dct_config_streams`, where
  `$EE_*` references and dAuth placeholders are resolved in memory. CaptureManager gets only
  runtime-eligible pipelines with redacted `PLUGINS`.
- With private startup intake enabled, stock serving workers can read `HF_TOKEN` from
  `$EE_HF_TOKEN` or `$HF_TOKEN` and `OPENAI_API_KEY` from `$EE_OPENAI_API_KEY`.
  Put these references in the instance's `STARTUP_AI_ENGINE_PARAMS`, directly for one
  engine or under its engine name. An eligible worker resolves the token when it initializes.
  The local vLLM agent also accepts a Hugging Face reference in `HUGGINGFACE_API_TOKEN`.
  Runtime configuration keeps these references without their values. A protected reference in a
  generic field such as workload `ENV` resolves to an unset value and produces a warning.
  Supply a workload's own credential through its job configuration.
- An enabled MinIO uploader with required private credentials fails startup when a configured
  account reference or field is unusable. `ACCESS_KEY` pairs with `$EE_MINIO_ACCESS_KEY`, and
  `SECRET_KEY` pairs with `$EE_MINIO_SECRET_KEY`. An unavailable optional uploader stays disabled.
- The capture builder copies canonical `PLUGINS` directly for plain JSON trees,
  avoiding environment resolution whose result would immediately be discarded.
  Custom containers/leaves and explicit custom environment mappings retain the
  legacy traversal, copy hooks and errors. Non-ASCII environment references and
  inputs exceeding the shape probe's recursion capacity also use the legacy path.
  Keep detached ownership, per-call
  environment freshness and snapshot locks unchanged. Run
  `test_capture_config_copy`, `test_admin_pipeline_capture_snapshot` and the
  runtime-secret regressions in the controlled E2 image with its real dependencies.
- The recurring admin capture snapshot selects and copies only the eligible canonical
  `admin_pipeline` under the runtime configuration lock, then applies the usual capture-safe
  builder outside the lock. Do not route this lane through the all-stream snapshot or cache
  its result: unrelated pipelines must not be traversed, and configuration/environment
  changes must remain visible on the next call.
- Pipelines with unresolved dAuth secrets are withheld and retried by one tracked worker. The cache
  key is pipeline name, job ID, `DEEPLOY_SPECS.date_updated` and the canonical `PLUGINS` hash; a
  fetch result applies only if the canonical snapshot is unchanged.
- Persistence barriers restore canonical references on direct saves and command deltas (including
  dotted instance keys and batches) and reject unsafe structural changes to protected lists.
  Config-merge diagnostics log keys and change state, never values.
- `cmdapi_build_pipeline_config()` lets callers stage exact command metadata before dispatch.

## Serving and training

- Repeated startup failure leaves only that serving worker unavailable. It emits the existing
  high-severity serving notification once and remains retryable after a 60-second code-owned
  cooldown; it must not raise into the orchestrator, restart the shared Edge node or stall every
  node loop. Ordinary startup and unexpected-exit cleanup exceptions use the same policy; retained
  cleanup ownership fences replacement generations. Successful startup clears the consecutive
  failure count and cooldown.
- Serving profiles with `REDACT_CONTENT_LOGS` do not persist prediction error inputs or exception
  tracebacks, and report only bounded exception-class metadata. Actual workers expose this contract
  through `get_server_capability(handle, 'PRIVATE_SERVING_FAILURE_REDACTION') == 1`; absent, partial
  and arbitrary markers fail closed. Ordinary profiles retain their existing error dumps.
- Main-loop exception artifacts retain bounded runtime type, cardinality, array-shape, stage and
  code-location metadata. They do not serialize per-lap capture, inference, business or outbound
  values, dictionary keys, exception messages or traceback source text. Canonical redacted pipeline
  configuration remains available in the artifact. Object-tree diagnostics are suppressed whenever
  an actual worker enables content redaction, including memory-alert and exception paths.

- A heartbeat collects one GPU observation and reuses it for payload, device
  selection and performance text; there is no cross-heartbeat cache. Empty or
  failed observations select CPU without retrying within that transaction.
  Standalone `ServingManager.default_cuda` remains fresh; device-index validation,
  historical formatting fallbacks and telemetry units are unchanged. The focused
  real-import test is `business/test_framework/test_status_gpu_snapshot.py`;
  its synthetic hardware observations do not certify CUDA/NVML availability.
- SHM admission uses `.size` only for exact NumPy ndarrays; subclasses and
  nonarrays keep legacy shape-reduction/error behavior. This avoids a reduction,
  not a frame copy. Slot ownership, metadata, transfer, ACK and cleanup are
  unchanged. `python -m unittest naeural_core.utils.test_shared_memory_admission`
  exercises tiny real OS allocations; pre-existing zero-dimension restoration
  behavior is not repaired by this optimization.
- GPU telemetry (`Logger.gpu_info`) does not force Python garbage collection or
  clear CUDA allocator caches. Reported GPU memory includes existing cached
  allocations; use explicit model/lifecycle cleanup when reclamation is intended.
  Run `python naeural_core/core_logging/logger_mixins/test_gpu_mixin.py` for this contract.
- Serving handles keep `MODEL_INSTANCE_ID`, so one serving class can run several model instances
  as separate servers on the same node.
- Prediction restarts an unexpectedly exited physical worker using its saved startup settings, including
  when the request uses a covered alias. A deliberate stop discards those settings. Planned child
  stops reserve the old handles until process and IPC cleanup completes.
- Live consumers keep their serving worker warm. For an unused worker, the effective idle timeout is
  chosen at startup in this order: explicit instance startup, explicit node serving environment,
  AI-engine default, model default, then 3,600 seconds.
- The `structured` training signature takes `INPUT_FIELDS`, `OUTPUT_FIELDS`, `TASK_MATRIX`,
  `EXPORT_FORMATS`, `ALLOW_NESTED_INPUTS` and `ALLOW_NESTED_OUTPUTS`. It derives vocab and schema from
  the train split, requires TorchScript export, attempts GGUF (which may end blocked) and emits
  `METADATA.SERVING_MODEL_CONFIG`.
- AI engine `th_structured` serves that TorchScript on the same node from `MODEL_PATH` plus inline
  fields or `MODEL_CONFIG_PATH`, without MinIO.
- SHM diagnostics (`EE_SHM_DIAGNOSTICS`) are opt-in, bounded and time-limited; see the SHM docs and
  run `utils/test_shm_diagnostic_evidence.py` and `utils/test_shm_diagnostic_transport.py`.
