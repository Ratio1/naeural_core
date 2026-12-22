#global dependencies
import json
import re
import os
import traceback
import numpy as np

from collections import deque
from time import monotonic, perf_counter, sleep, time
from threading import Lock, Thread
from copy import deepcopy

#local dependencies
from naeural_core import constants as ct

from naeural_core.main.app_monitor import ApplicationMonitor
from naeural_core.main.net_mon import NetworkMonitor
# Runs the periodic state saves (chain store, network monitor), each on a background thread of its own.
from naeural_core.main.serialization_manager import SerializationManager
from naeural_core.main.command_handlers import ExecutionEngineCommandHandlers
# The nodes that send no start-up dAuth request (VPN deployments and seed nodes): the dAuth warning leaves them out.
from naeural_core.main.orchestrator_mixins.managers_init import node_keeps_authorized_addrs
from naeural_core.main.orchestrator_mixins import (
  _ValidateConfigStartupMixin,
  _ManagersInitMixin,
  _OrchestratorUtils
)
from naeural_core.data import CaptureManager
from naeural_core.config import ConfigManager
from naeural_core.config.runtime_dauth_credentials import (
  DAUTH_CREDENTIALS_KEY, RuntimeDauthCredentials, get_dauth_credentials,
)
from naeural_core.config.runtime_secret_resolution import (
  RuntimeSecretResolutionError,
  build_capture_pipeline_config,
  build_runtime_pipeline_config,
  contains_dauth_secret_placeholder,
  extract_dauth_plugins_secret_tree,
  get_dauth_pipeline_identity,
)
from naeural_core.business import BusinessManager
from naeural_core.business.deployment_lifecycle import OPERATION_KEY, SERVICE_KEY
from naeural_core.comm import CommunicationManager
from naeural_core.comm.communication_manager import node_is_secured
from naeural_core.serving import ServingManager
from naeural_core.io_formatters import IOFormatterManager
from naeural_core.heavy_ops import HeavyOpsManager
from naeural_core.main.main_loop_data_handler import MainLoopDataHandler
from naeural_core.remote_file_system import FileSystemManager
from naeural_core.bc import DefaultBlockEngine
from ratio1.comm.mqtt_wrapper import MQTTWrapper
from ratio1.const.base import dAuth
from ratio1.const.environment import ENVIRONMENT, MQTT_ENV_KEYS

from naeural_core.ipfs import R1FSEngine

import json


from naeural_core.serving.ai_engines.utils import (
  get_serving_process_given_ai_engine,
  get_params_given_ai_engine
)

from naeural_core import DecentrAIObject
from naeural_core import Logger
from naeural_core.local_libraries import _ConfigHandlerMixin
from naeural_core.utils.plugins_base.bc_wrapper import BCWrapper

from naeural_core.main.ver import __VER__ as __CORE_VER__

try:
  from ver import __VER__ as __APP_VER__
except:
  __APP_VER__ = None

SHUTDOWN_DELAY = 5

CHECK_AND_COMPLETE_ITERATIONS = 30 # how many iterations to wait for the dAuth completion
CHECK_AND_COMPLETE_SLEEP_PERIOD = 30 # how many seconds to wait between iterations
CHECK_AND_COMPLETE_TIMEOUT = CHECK_AND_COMPLETE_ITERATIONS * CHECK_AND_COMPLETE_SLEEP_PERIOD
# Longest pause, in seconds, between two start-up dAuth rounds: the pause doubles after each round that brought no
# variables and stops growing here.
CHECK_AND_COMPLETE_MAX_PAUSE = 300
CHECK_NODE_ORACLES_EVERY = 15 * 60  # How many seconds to wait between oracle checks
NODE_ORACLE_REFRESH_THREAD_SLEEP = 5
RUNTIME_SECRET_RESOLVER_POLL_SECONDS = 0.25
# Seconds after the node's first heartbeat within which a main-loop stop before the first lap is the normal
# start (the admin plugins are being loaded) and not a dangerous stop. A start that has not reached its first
# lap by then is taken as hung.
MLSTOP_STARTUP_GRACE = 600
RUNTIME_SECRET_RETRY_MAX_SECONDS = 30
# Longest wait, in seconds, before a pipeline's dAuth secret request is sent again after a ValueError: dAuth
# refused it for good, or its answer or bundle cannot be accepted as it is. Any other failure keeps the 30 s above.
RUNTIME_SECRET_REFUSED_RETRY_MAX_SECONDS = 300
RUNTIME_SECRET_REQUEST_TIMEOUT = (5, 20)
RUNTIME_SECRET_REQUEST_DEADLINE_SECONDS = 25
RUNTIME_SECRET_SHUTDOWN_JOIN_SECONDS = 2
RUNTIME_SECRET_REQUEST_JOIN_SECONDS = 26


SHUTDOWN_RESET_FILE = "/shutdown_reset"

class Orchestrator(DecentrAIObject, 
                   ExecutionEngineCommandHandlers,
                   _ValidateConfigStartupMixin,
                   _ManagersInitMixin,
                   _ConfigHandlerMixin,
                   _OrchestratorUtils,
                   ):

  def __init__(self, log : Logger, dauth_credentials=None, **kwargs):
    """Initialize orchestrator runtime state and manager placeholders.

    Sets every manager to None and creates the main-loop, runtime-secret and shutdown state before the base
    object constructor runs, because that constructor calls ``startup()``. Two fields serve CPU savings in
    the runtime-secret resolver and the plugin loop, and are created here so they are read as plain attributes:
    ``_runtime_secret_settled_streams`` (the pipelines dict a resolver pass left with nothing pending,
    so later passes on the same dict return at once) and ``_mean_loop_freq_cache`` (the last main-loop rate
    handed to plugins, reused for up to one second).

    Parameters
    ----------
    log : Logger
      Runtime logger.
    dauth_credentials : RuntimeDauthCredentials or None
      Node credentials already taken from the environment, if startup constructed them.
    **kwargs
      Additional object initialization arguments.

    Returns
    -------
    None

    Examples
    --------
    >>> eng = Orchestrator(log=l)
    >>> return_code = eng.main_loop()
    """
    if __APP_VER__ is None:
      self.__version__ = __CORE_VER__
      # This is a bit ambiguous, but we want to use __version__ as the default 
      self.core_version = None
    else:
      self.__version__ = __APP_VER__
      self.core_version = __CORE_VER__

    self.__loop_stage = -1
    self.__main_loop_stopped = False
    self.__main_loop_stopped_count = 0 
    self.__main_loop_stopped_time = None
    self.__main_loop_stop_at_stage = None
    self.__main_loop_last_stage_change = time()
    self.__main_loop_stoplog = []
    self.__simulated_mlstops = 0
    self.__last_local_info_save = time()    
    self.__save_local_address_error_logged = False
    
    self.__is_supervisor_node = None
    self.__evm_network = None


    self._capture_manager : CaptureManager              = None
    self._comm_manager : CommunicationManager           = None
    self._config_manager : ConfigManager                = None
    self._business_manager : BusinessManager            = None
    self._serving_manager : ServingManager              = None
    self._io_formatter_manager : IOFormatterManager     = None
    self._heavy_ops_manager : HeavyOpsManager           = None
    self._file_system_manager : FileSystemManager       = None
    self._blockchain_manager : DefaultBlockEngine       = None
    
    self._r1fs_engine : R1FSEngine                      = None
    self._bc : BCWrapper                               = None

    self._data_handler : MainLoopDataHandler = None

    # Keep one holder for this node and pass consumers the existing runtime service reference.
    self._app_shmem = {}
    if dauth_credentials is None and hasattr(ct, 'DAUTH_CLOUDFLARE_KEYS'):
      dauth_credentials = RuntimeDauthCredentials(
        private_startup=getattr(ct, 'PRIVATE_STARTUP_CREDENTIALS', False) is True,
      )  # Support embedding the new node without the standard launcher.
    if dauth_credentials is not None:
      self._app_shmem[DAUTH_CREDENTIALS_KEY] = dauth_credentials
    self._app_monitor = None
    self._network_monitor = None
    self._last_checked_main_loop_iter = None

    self.__done = False
    self._last_heartbeat = -100000 # large value for 1st HB trigger
    self._recorded_first_object_tree = False
    self._main_loop_counts = {'ITER' : 0, 'VOID_ITER' : 0}
    self._last_main_loop_pass_time = perf_counter()
    self._heartbeat_counter = 0
    self._current_dct_config_streams = {}
    self._runtime_dct_config_streams = {}
    self._runtime_config_lock = Lock()
    self._runtime_secret_cache = {}
    self._runtime_secret_retry_state = {}
    # The pipelines dict on which the last resolver pass left nothing pending. While it is still the current
    # dict the resolver pass (every 0.25 s) returns at once instead of copying and walking every pipeline.
    self._runtime_secret_settled_streams = None
    # (monotonic time, value) of the last mean main-loop rate. Plugins ask for it on every lap they run; it
    # is recomputed only once the cached value is a second old.
    self._mean_loop_freq_cache = None
    self._should_send_initial_log = False
    self._initial_log_sent = False
    self._last_offline_log = 0
    self.loop_timings = deque(maxlen=3600)
    self._reset_timers = False
    self.__is_mlstop_dangerous = False
    self._last_timers_dump = time()
    self._last_node_status_warning = None
    self._last_oracle_update = 0

    self._payloads_count_queue = deque(maxlen=1000)
    self._payloads_count_queue.append(0)
    self._payloads_count_queue.append(0)

    self._return_code = None
    self._thread_async_comm = None
    self._thread_node_oracle_refresh = None
    self._thread_runtime_secret_resolver = None
    self._thread_admin_pipeline_collect = None
    self._in_shutdown = False
    self._non_business_payloads = deque(maxlen=100)
    self.__node_oracle_refresh_lock = Lock()
    self.__capture_manager_lock = Lock()
    self._admin_pipeline_collect_last_loop_ts = None
    self._admin_pipeline_collect_last_progress_ts = None
    self._admin_pipeline_collect_last_warning_ts = 0
    self._admin_pipeline_collect_consecutive_failures = 0
    self._use_summary_oracle_refresh = False
    self.__cached_summary_registry = ()
    self.__cached_node_oracles = []
    self.__node_oracle_refresh_version = 0
    self.__node_oracle_apply_version = 0

    super(Orchestrator, self).__init__(log=log, prefix_log='[MAIN]', **kwargs)
    return


  def set_loop_stage(self, stage, is_dangerous=True):
    with self.log.managed_lock_resource('set_loop_stage_for_logging'):
      self.__is_mlstop_dangerous = is_dangerous
      if not self.__loop_stage != stage:
        self.__main_loop_last_stage_change = time()
      # endif main loop stopped
      self.__loop_stage = stage
    # endwith lock
    return

  
  def P(self, s, color=None, **kwargs):
    if color is None or (isinstance(color,str) and color[0] not in ['e', 'r']):
      color = ct.COLORS.MAIN
    super().P(s, prefix=False, color=color, **kwargs)
    return  


  def startup(self):
    """
    Start the node-wide helpers that must exist before any manager or plugin, then announce the node.

    Runs once, from the constructor (the base object calls it at the end of its own ``__init__``). It
    starts the SerializationManager, which runs the periodic state saves of the chain store and the network
    monitor on background threads, one per save, so that neither saves on its own thread. It then logs the
    start banner, applies an ``EE_DEVICE`` override, loads the admin pipeline config, starts the application
    timer and validates the startup config.

    Returns
    -------
    None

    Notes
    -----
    Because this runs from the constructor, the SerializationManager exists on both paths that later
    reach ``close_main_loop``: the main loop's ``finally`` and a forced shutdown before the main loop starts.
    """
    super().startup()    
    # Start the state saver before any manager or plugin exists, so the plugins that keep state can register
    # their saves instead of writing on their own threads. startup() runs from the constructor, so the saver
    # also exists on every path that reaches close_main_loop().
    SerializationManager.start(self.log)
    self.P(
      "Starting Execution Engine '{}' v.{}, core {}, (WORK_OFFLINE={})".format(
        self.cfg_eeid, self.__version__, self.core_version,
        self.cfg_work_offline,
      ),
      boxed=True
    )
    if self.runs_in_docker:
      self.P("Running in Docker container detected.")
    self._maybe_env_and_docker_setup()
    
    self.__admin_pipeline = None
    self.__get_admin_pipeline_config()
    
    self.log.start_timer(ct.TIMER_APP)
    
    self.validate()   
    # here we can run `_init_all_processes` or we can run it (better) in the main loop
    return
  
  def validate_config_startup(self):
    self.P("Running config validation...")
    ee_id = self.cfg_eeid
    # check if ee_id contains only letters, numbers, underscores and dashes
    if not self.log.is_url_friendly(ee_id):
      self.P("EE_ID '{}' contains invalid characters. Only letters, numbers, underscores and dashes are allowed.".format(ee_id), color='error')
    else:
      self.P("EE_ID '{}' is valid.".format(ee_id))
    seconds_heartbeat = self.config_data.get(ct.SECONDS_HEARTBEAT, 1e3)
    if seconds_heartbeat > ct.MAX_SECONDS_HEARTBEAT:
      self.P("WARNING: seconds_heartbeat is set to a very high value: {}s and will default to {}".format(
        seconds_heartbeat, ct.MAX_SECONDS_HEARTBEAT), color='r'
      )
    else:
      self.P("Seconds heartbeat set to: {}s".format(seconds_heartbeat))
    return
  
  ####### pre-init area
  
  @property
  def evm_network(self):
    return self.__evm_network
  
  
  @property
  def cfg_system_temperature_check(self):
    return self.config_data.get('SYSTEM_TEMPERATURE_CHECK', True)
  
  
  @property
  def runs_in_docker(self):
    # this must be same as in Dockerfile
    is_docker = str(os.environ.get('AINODE_DOCKER')).lower() in ["yes", "true"]
    return is_docker
  
  @property 
  def docker_env(self):
    docker_env = os.environ.get('AINODE_ENV')
    return docker_env

  @property 
  def docker_source(self):
    docker_source = os.environ.get('AINODE_DOCKER_SOURCE')
    return docker_source

  @property
  def debug_simulated_mlstop(self):
    return self.config_data.get('DEBUG_SIMULATED_MLSTOP', 0) or 0

  @property
  def debug_simulated_mlstop_start(self):
    # How many iterations to wait before simulating a main loop stop.
    return self.config_data.get('DEBUG_SIMULATED_MLSTOP_START', 0) or 0

  @property
  def debug_simulated_mlstop_count(self):
    return self.config_data.get('DEBUG_SIMULATED_MLSTOP_COUNT', 0) or 0

  def _maybe_env_and_docker_setup(self):    
    default_device = os.environ.get('EE_DEVICE')
    if default_device is not None:
      self.P("WARNING: Found DEFAULT_DEVICE overwrite in OS env: '{}'. Make sure this is as intended!".format(default_device), color='r')
      if 'SERVING_ENVIRONMENT' not in self.config_data:
        self.config_data['SERVING_ENVIRONMENT'] = {}      
      self.config_data['SERVING_ENVIRONMENT']['DEFAULT_DEVICE'] = default_device
    return
  
  def _check_and_complete_environment_variables(self):
    """
    Complete the node's environment variables from dAuth at start-up, retrying within a time limit.

    Calls ``blockchain_manager.dauth_autocomplete`` in rounds until it returns either None or a non-empty
    dict of variables, pausing after each round that returns an empty dict: a random 16-29 s after the first
    such round, twice as long after each further one, at most ``CHECK_AND_COMPLETE_MAX_PAUSE`` (300 s). No new
    round starts, and a pause in progress ends, once ``CHECK_AND_COMPLETE_TIMEOUT`` seconds (900 s) have passed
    or a stop was requested (``request_stop``, called by the SIGTERM handler); the node then continues with its
    local environment.
    When dAuth returned variables, the logger config is reloaded so they take effect.

    Each round first sends a new-key announcement that still waits for dAuth's confirmation
    (``_maybe_announce_node_key``), and after the request switches to a new node key when the answering dAuth
    oracle reported the current one as revoked (``_rotate_revoked_node_key``); the next round then asks
    with the new key.

    The first round allows up to five tries; every later round at most two, so one failure that is not
    "busy" is retried once instead of ending dAuth. Before, every round could make five tries, so a round
    started just before the limit could overrun it by a whole five-try round.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Notes
    -----
    An empty dict means no variables yet (for example a busy oracle), so another round is made. None means
    that no further round is useful: ``dauth_autocomplete`` gave up on the request (a bad URL, or on its
    last try a failure that is not "busy", such as a refused connection, a connect timeout or a status like
    530), or dAuth is not used on this deployment (with a VPN the SDK returns None without sending a
    request). A warning is logged when the node continues without dAuth variables at the time limit, after
    a stop request, or because a round ended on None on a node that asks dAuth, the first round included
    (before, a first-round None was not warned, so a worker whose only round failed ran with no allowed
    senders without a word). A VPN deployment and a seed node, which get None in the first round without a
    request (``node_keeps_authorized_addrs``), are not warned. A stop request does not interrupt the request
    in progress; it ends the pause in progress within a second.

    An empty dict is also what a refusal looks like here (a node key that is not linked to a license, a
    revoked key, a release that is too old): the answer carries no variables either. Before, every empty
    round was followed by the same 16-29 s pause, so a refused node made about 40 rounds in its 900 s and,
    restarted by its host, went on at that rate for good; many such nodes kept the oracles' dAuth thread busy
    refusing. With the growing pause a node makes 6 or 7 rounds in that time. The price is paid by a
    licensed node that meets busy oracles several times in a row: its later rounds come later. The pause that
    is running when the time limit passes ends there, within a second, and no round follows it: the node
    continues about 900 s after it began to ask, as it did with the short pauses, and not up to 300 s later.

    The private credential holder validates signed broker assignments before any returned environment
    values take effect. An unusable MQTT assignment retries like an empty reply. A signed worker role
    takes effect immediately so a prior oracle cannot keep its exclusive grants.

    Examples
    --------
    >>> self._check_and_complete_environment_variables()   # refused: rounds at about 0, 22, 67, 157, 337, 637 s
    """
    
    self.P(f"Node <{self.eth_address}> completing setup for network <{self.evm_network}>...")
    start_ts = time()
    done = False
    tries = 0
    rotated_revoked_key = False
    # Stays None when a stop was requested before the first round, so the checks after the loop still work.
    dct_env_output = None
    # Older Edge issuer plugins still look for their provisioning in the environment.
    credentials = get_dauth_credentials(getattr(self, '_app_shmem', None))
    register_login = getattr(MQTTWrapper, 'register_node_login', None)  # Older SDKs keep their existing login.
    mqtt_capabilities = {dAuth.DAUTH_SENDER_MQTT_JWT_KEY: True} if register_login and credentials is not None else {}
    installed = {}  # Only an accepted nonempty reply reaches config reload.
    # A stop requested during start-up (request_stop, called by the SIGTERM handler) ends the wait: no new
    # round starts, so a node that is asked to stop does not keep waiting for dAuth up to the time limit.
    while not done and (time() - start_ts) < CHECK_AND_COMPLETE_TIMEOUT and self._return_code is None:
      tries += 1
      self._maybe_announce_node_key()
      dct_env_output = self.blockchain_manager.dauth_autocomplete(
        dauth_endp=None,  # get automatically
        add_env=credentials is None,  # Core installs the operating fields after validating the private reply.
        private_credentials=credentials is not None,  # Enable private intake with the matching Edge consumers.
        debug=False,
        # Five tries in the first round; each later round sends at most two requests, so one failure that is
        # not "busy" (a refused connection, a status like 530) is retried once instead of ending dAuth for
        # good, and a round that starts near the end cannot overrun CHECK_AND_COMPLETE_TIMEOUT by a whole
        # five-try round.
        max_tries=5 if tries == 1 else 2,
        sender_alias=self.cfg_eeid,
        **mqtt_capabilities,
      )
      if self.blockchain_manager.dauth_revoked_by is not None:
        if credentials is not None:
          credentials.accept({})  # A revoked identity must never retain its grant snapshot.
        self._rotate_revoked_node_key()
        rotated_revoked_key = True
        dct_env_output = {}  # Only an accepted reply for the new identity can finish bootstrap.
      elif credentials is not None and dct_env_output:
        accepted = credentials.accept(dct_env_output)  # Busy or failed requests never reach the holder.
        if accepted is None:
          if dct_env_output.get("EE_SUPERVISOR") is False:
            os.environ["EE_SUPERVISOR"] = "false"  # Honor role changes even when the new broker cannot be used.
          self.P("Ignoring dAuth reply with an incomplete or invalid MQTT assignment. Retrying.", color='r')
          dct_env_output = {}  # Use the existing stop-aware startup retry and preserve the previous broker.
        else:
          # Keep the SDK's legacy encoding for operating settings while the private snapshot holds credentials.
          os.environ.update({key: value if isinstance(value, str) else json.dumps(value)
                             for key, value in accepted.items()})
          installed = accepted
      # None ends requests, an accepted reply completes setup and an empty reply retries.
      done = (dct_env_output is None) or (isinstance(dct_env_output, dict) and len(dct_env_output) > 0)

      if not done:
        elapsed = time() - start_ts
        # The random 16-29 s that followed every empty round before.
        pause = CHECK_AND_COMPLETE_SLEEP_PERIOD / 2 + np.random.randint(1, CHECK_AND_COMPLETE_SLEEP_PERIOD // 2)
        # Now only after the first empty round: twice as long after each further one, at most 300 s. An empty
        # answer is a busy oracle or a refusal, and neither is helped by asking again every 16-29 s.
        pause = min(pause * 2 ** (tries - 1), CHECK_AND_COMPLETE_MAX_PAUSE)
        self.P(f'Retrying dAuth completion({tries} tries so far in {elapsed:.1f}s), next try in {pause:.0f}s...')
        # Slept one second at a time: a pause of up to 300 s must not hold back a stop request, and it ends at
        # the time limit. Slept in full, the last pause ended up to 300 s past the limit.
        for _ in range(int(pause)):
          if self._return_code is not None or time() - start_ts >= CHECK_AND_COMPLETE_TIMEOUT:
            break
          # One second of the pause.
          sleep(1)
    # endwhile not done

    # Warn also when a round ended on None on a node that asks dAuth: the round gave up on a failure that is not
    # "busy" (a refused connection, a status like 530). The node then runs on its local environment, with no allowed
    # senders from dAuth, until it restarts, and the log must say so. The first round too: before, a None there was
    # never warned, so a worker whose only round failed refused every oracle command without a word. A VPN deployment
    # and a seed node get None in the first round without sending any request (node_keeps_authorized_addrs: the
    # nodes that keep their allowed senders across restarts), and are not warned.
    if not done or (dct_env_output is None and (tries > 1 or not node_keeps_authorized_addrs())):
      detail = 'Continuing with local environment...'
      if rotated_revoked_key and credentials is not None:
        detail = 'The new node key has no dAuth grants. Credentials bound to the revoked key were cleared.'
      self.P(f'WARNING: <{self.eth_address}> could not retrieve dAuth ({tries} rounds in {time() - start_ts:.1f}s, '
             f'limit {CHECK_AND_COMPLETE_TIMEOUT}s). {detail}')

    if dct_env_output is not None and len(dct_env_output) > 0:
      # Show operating keys only, including the defaulted port installed by the private path.
      if credentials is None:
        installed = dct_env_output  # The SDK installed the legacy response directly.
      elif register_login is not None:
        self._register_node_mqtt_login(register_login, installed, credentials.get(ENVIRONMENT.EE_MQTT))
      self.P(f'Reloading config due to dAuth modification of following env vars: {sorted(installed)}')
      self.log.reload_config()
      self.P("Config reloaded.")
    return

  def _register_node_mqtt_login(self, register, settings, password):
    """Prepare per-node broker login renewal from the accepted startup profile.

    The slot is available before the orchestrator starts any connection threads.
    Renewal uses the same long-lived blockchain identity and leaves settings
    and the existing broker assignment untouched.

    Parameters
    ----------
    register : callable
      Method exposed by SDK versions with per-node MQTT renewal.
    settings : dict
      Operating settings already validated by the private credential holder.
    password : str or None
      Initial private MQTT password from the same grant.

    Returns
    -------
    None

    Examples
    --------
    >>> # The normal startup path registers a verified per-node grant before manager initialization.
    """
    username = settings.get(ENVIRONMENT.EE_MQTT_USER)
    if not username or not username.startswith('0xai_') or username != self.e2_address:
      return  # A shared static user or unrelated login never installs a renewal source.
    sdk_mqtt_login = getattr(self.blockchain_manager, '_request_mqtt_login', None)

    def request_token():
      """Read the same node's replacement login from a single verified reply.

      Use the shared SDK result when supported so its login slot can report a
      safe failure reason. Preserve the legacy callback for older SDKs.

      Parameters
      ----------
      None

      Returns
      -------
      tuple, str or None
        The SDK's verified pair and failure class, or the legacy token from
        the expected user. The MQTT wrapper validates either form before use.

      Examples
      --------
      >>> # A server returning a shared login cannot replace the node's token.
      """
      if callable(sdk_mqtt_login):
        return sdk_mqtt_login(sender_alias=self.cfg_eeid)  # Keep bounded requests and reason logging in the SDK.
      reply = self.blockchain_manager.dauth_autocomplete(
        add_env=False, max_tries=1, request_timeout=(10, 60), mqtt_renewal=True, sender_alias=self.cfg_eeid,
      )
      if isinstance(reply, dict) and reply.get(ENVIRONMENT.EE_MQTT_USER) == username:
        return reply.get(ENVIRONMENT.EE_MQTT)  # The wrapper checks the claim and remaining lifetime.
      return None

    # Pin the routing and security scope to the startup assignment, not the renewal reply.
    hosts = [settings[ENVIRONMENT.EE_MQTT_HOST], *settings[ENVIRONMENT.EE_MQTT_HOSTS]]
    secured = settings.get(ENVIRONMENT.EE_MQTT_SECURED)
    if secured is None:
      secured = settings.get(ENVIRONMENT.EE_SECURED)
    session_keys = MQTT_ENV_KEYS | {ENVIRONMENT.EE_ROOT_TOPIC_ENV_KEY}
    broker_grant = {key: value for key, value in settings.items() if key in session_keys}
    broker_grant[ENVIRONMENT.EE_MQTT] = password  # Keep the original, scoped credential for matching session transport.
    register(username, password, request_token, hosts, settings[ENVIRONMENT.EE_MQTT_PORT],
             str(secured).strip().upper() in ("TRUE", "1"),
             owner_engine=self.blockchain_manager, broker_grant=broker_grant)

  def _rotate_revoked_node_key(self):
    """
    A dAuth oracle reported this node's key as revoked: switch to a new key (the old
    key file is archived; the blockchain manager keeps the announcement) and send the
    announcement right away.
    """
    old_address = self.e2_address
    self.blockchain_manager.rotate_private_key()
    self.save_local_address()
    self.P(
      f"Node key {old_address} was revoked. New node key:\n"
      f"  {self.e2_address}\n  ETH: {self.eth_address}\n"
      f"The license owner must link this ETH address to the license in the dApp.",
      color='r', boxed=True,
    )
    self._maybe_announce_node_key()
    return

  def _maybe_announce_node_key(self):
    """
    Send the saved new-key announcement to dAuth until dAuth confirms it stored this
    node's address for the revoked key. dAuth keeps only the first announcement, so a
    different stored address is final and only logged.
    """
    announcement = self.blockchain_manager.pending_node_key_announcement()
    if announcement is None:
      return
    try:
      result = self.blockchain_manager.dauth_announce_node_key(announcement)
    except Exception as exc:
      self.P(f"Node key announcement failed, will retry: {exc}", color='r')
      return
    stored = result.get('new_node')
    if stored == self.e2_address and result.get('confirmed'):
      self.P(f"dAuth confirmed the new node key for {announcement.get('EE_SENDER')}.", color='g')
    elif stored not in (None, self.e2_address):
      self.P(
        f"dAuth already holds another new key ({stored}) for {announcement.get('EE_SENDER')}. "
        f"The license owner must link this node's ETH address {self.eth_address} by hand.",
        color='r', boxed=True,
      )
    else:
      return  # not stored or not confirmed yet: retry on the next dAuth attempt
    self.blockchain_manager.node_key_announcement_done()
    return

  ####### end pre-init area

  def logger_debugger(self):
    """
    Debugger thread that should print periodically who has the logger lock and how long it has it.
    Returns
    -------

    """
    last_print_time = time()
    print_period = 300
    while True:
      try:
        if time() - last_print_time > print_period:
          last_print_time = time()
          locks = {
            k: v.locked()
            for k, v in self.log._lock_table.items()
          }
          current_lock_owner = None
          locks_str = '\n'.join([
            f"{k}: {'locked' if v else 'unlocked'}" for k, v in locks.items()
          ])
          print(f"Lock acquired by:\n{locks_str}", flush=True)
          sleep(print_period)
        # endif time() - last_print_time > print_period
      except Exception as exc:
        pass
    # endwhile
    return


  def _init_all_processes(self):
    """
    Start the node's processes: blockchain identity, start-up dAuth, network monitor, managers and threads.

    In order: the main-loop data handler and the application monitor; the private blockchain engine and the reset
    of the allowed senders (before dAuth, which fills them again); the EVM network and the node's location; the
    start-up dAuth (``_check_and_complete_environment_variables``) and the supervisor flag it may set; the network
    monitor; the managers (config, comm, capture, serving, business and the others) and the runtime secret
    resolver; then the threads: asynchronous communication, the admin pipeline's input collection when
    configured, and the node oracle refresh.

    Direct-heartbeat nodes refresh oracle identities from epoch history. A regular worker which receives
    authorized NetMon summaries resolves registry members from fresh summary keys. A worker without
    either source keeps its startup allowed senders and logs once when it cannot refresh.

    Returns
    -------
    None

    Raises
    ------
    ValueError
      When the node has no address after the blockchain engine started.

    Notes
    -----
    Runs once, from ``main_loop`` before its first lap. The check of the allowed senders reads the
    allowed-senders file once on a node which lacks a direct peer heartbeat feed.

    Examples
    --------
    >>> self._init_all_processes()   # Start the configured identity feed after dAuth.
    """
    self._data_handler = MainLoopDataHandler(log=self.log, owner=self, DEBUG=self.DEBUG)
    self._app_monitor = ApplicationMonitor(log=self.log, owner=self)

    self._initialize_private_blockchain()
    # must run before dAuth, which repopulates the allowed senders
    self._maybe_reset_authorized_addrs()
    if self.e2_address is None:
      raise ValueError("Node address is `None`. Check your node configuration and network settings.")

    # set the EVM network
    self.__evm_network = self.blockchain_manager.evm_network
    # end set EVM network

    if self._app_monitor is not None:
      self._app_monitor.configure_location(self.__evm_network)
      self._app_shmem['location_data'] = self._app_monitor.location_data

    self.save_local_address()

    ### at this point we should check if the authentication information is available in the
    ### environment and if not we should pool the endpoint for the information    
    self._check_and_complete_environment_variables()
    # just after completed the dAuth we can check the supervisor status 
    _is_super = os.environ.get("EE_SUPERVISOR", False)
    self.__is_supervisor_node = self.log.str_to_bool(_is_super)
    self.P(f"SUPERVISOR = {self.is_supervisor_node} ({_is_super})", boxed=True)
    ### following the env update we can proceed with the managers initialization
    ### at this point the env can be considered complete and can have updates such as:
    ### - era information
    ### - external storages
    ### - list of whitelisted nodes <=== extremely important for new nodes that must accept supervisor based 
    ###   distributions of jobs
    
    
    self._network_monitor = NetworkMonitor(
      node_name=self.cfg_eeid, node_addr=self.e2_address,
      log=self.log, DEBUG=self.DEBUG,
      blockchain_manager=self._blockchain_manager,
      environment_variables={
        **(self.cfg_communication_environment or {}),
        "IS_SUPERVISOR_NODE": self.is_supervisor_node,
      },
    )

    self._app_shmem['network_monitor'] = self._network_monitor
    self._app_shmem['config_startup'] = self.config_data
    self._app_shmem['get_node_running_time'] = self.get_node_running_time
    self._app_shmem[ct.CALLBACKS.MAIN_LOOP_RESOLUTION_CALLBACK] = self._get_mean_loop_freq
    self._app_shmem[ct.CALLBACKS.INSTANCE_CONFIG_SAVER_CALLBACK] = self.save_config_pipeline_instance
    self._app_shmem[ct.CALLBACKS.PIPELINE_CONFIG_SAVER_CALLBACK] = self.save_config_pipeline


    self._initialize_managers()
    self._start_runtime_secret_resolver_thread()

    self.log.register_close_callback(self._maybe_gracefull_stop)

    self._thread_async_comm = Thread(
      target=self.asynchronous_communication,
      args=(),
      name=ct.THREADS_PREFIX + 'async_comm',
      daemon=True,
    )

    self._thread_async_comm.start()

    if self.cfg_admin_pipeline_async_dispatch:
      self._start_admin_pipeline_collection_thread()

    # The communication manager records the actual CTRL subscription selected at startup.
    no_peer_heartbeats = self._comm_manager.should_register_local_self_heartbeat
    self._use_summary_oracle_refresh = no_peer_heartbeats and self._network_monitor.network_summary_status_enabled
    if no_peer_heartbeats and not self._use_summary_oracle_refresh:
      self.P("Node oracle refresh not started: this node receives no peer heartbeats and summary lookup is disabled.",
             color='y')
    if no_peer_heartbeats and not self.whitelist:
      self.P("No allowed command senders after start-up dAuth. Oracle commands require a validated allowed sender.",
             color='r')
    if not no_peer_heartbeats or self._use_summary_oracle_refresh:
      # Both modes use the existing bounded registry cadence and additive whitelist application.
      self._thread_node_oracle_refresh = Thread(
        target=self.node_oracle_refresh_loop,
        args=(),
        name=ct.THREADS_PREFIX + 'node_oracle_refresh',
        daemon=True,
      )
      # Started; the stop joins it.
      self._thread_node_oracle_refresh.start()

    if False:
      self._thread_logger_debugger = Thread(
        target=self.logger_debugger,
        args=(),
        name= ct.THREADS_PREFIX + 'logger_debugger',
        daemon=True
      )
      self._thread_logger_debugger.start()
    return
    
  def _initialize_managers(self):
    self.P("=================== Managers initialization procedure ===================")
    # io formatter and config manager should be initialized first time
    self._initialize_io_formatter_manager()
    self._initialize_config_manager()

    # the other managers can be initialized in any order
    self._initialize_r1fs()
    self._initialize_file_system_manager()
    self._initialize_heavy_ops_manager()
    self._initialize_comm_manager()
    self._initialize_capture_manager()
    self._initialize_serving_manager()
    self._initialize_business_manager()
    
    
    ## DEBUG SECTION BELOW
    # self._app_monitor.get_gpu_info()
    # self._app_monitor.get_basic_perf_info()
    ## END DEBUG SECTION
    sleep(4)
    msg = """Info:
==============================================================================
------------------------------------------------------------------------------

  All managers initialized:
      E2 name: {}
      E2 addr: {}
      {}
      
------------------------------------------------------------------------------
==============================================================================
    """.format(
      self.e2_id, self.e2_address, 
      "Node is SECURE" if self.is_secured else "Node is NOT SECURE",
    )
    self.log.P(msg, color='g' if self.is_secured else 'r')
    self.log.P("Heartbeats will {}contain pipeline data and will{} contain active plugins.".format(
      "" if self.cfg_hb_contains_pipelines else "NOT ",
      "" if self.cfg_hb_contains_active_plugins else "NOT ",
    ), color='r')
    self.save_local_address()
    return
  
  
  def _maybe_save_local_info(self):
    if (time() - self.__last_local_info_save) >= 10: # save local info every 10 seconds
      self.save_local_address()
      self.__last_local_info_save = time()      
    return


  def save_local_address(self):
    try:
      folder = self.log.get_data_folder()
      ## cleanup
      CLEANUP_FILES = ["local_address.txt", "local_address.json"]
      for fn in CLEANUP_FILES:
        fpath = os.path.join(folder, fn)
        if os.path.exists(fpath):
          os.remove(fpath)
      ## end cleanup
      try:
        addr_file = os.path.join(folder, ct.LocalInfo.LOCAL_INFO_FILE)
        current_epoch = self._network_monitor.epoch_manager.get_current_epoch()
        current_epoch_avail = self._network_monitor.epoch_manager.get_current_epoch_availability()
        last_5_epochs = self._network_monitor.epoch_manager.get_node_last_n_epochs(
          node_addr=self.e2_addr, n=5, autocomplete=True, as_list=False,
        )
      except:
        current_epoch = None
        current_epoch_avail = None
        last_5_epochs = None
      #endif
      data = {
        ct.LocalInfo.K_ADDRESS : self.e2_address,
        ct.LocalInfo.K_ALIAS   : self.e2_id,
        ct.LocalInfo.K_ETH_ADDRESS : self.eth_address,
        ct.LocalInfo.K_VER_LONG : f"v{self.__version__} | core v{self.core_version} | SDK {self.log.version}",
        ct.LocalInfo.K_VER_SHORT : f"v{self.__version__}",
        ct.LocalInfo.K_INFO : {
          'whitelist' : self.whitelist_full,
          'current_epoch' : current_epoch,
          'current_epoch_avail' : current_epoch_avail,
          'last_epochs'       : last_5_epochs,
          'evm_network'       : self.evm_network,
        },
      }
      try:
        data[ct.LocalInfo.K_INFO]['r1fs_id'] = self.r1fs_id
        data[ct.LocalInfo.K_INFO]['r1fs_online'] = self.r1fs_started
        data[ct.LocalInfo.K_INFO]['comm_last_active'] = self._comm_manager.default_comm_last_active
      except Exception as exc:
        self.P(f"Failed to get local info: {exc}", color='r')
      with open(addr_file, 'w') as f:
        f.write(json.dumps(data, indent=2))
    except Exception as e:
      if not self.__save_local_address_error_logged:
        self.P(f"Error saving local info: {e}\n{traceback.format_exc()}", color='r')
        self.__save_local_address_error_logged = True
    return


  def __get_admin_pipeline_config(self):
    """
    This method retrieves the admin pipeline configuration from the startup config then
    checks if all mandatory pipelines are present. If not, it adds them.
    """
    admin_pipeline = self.config_data.get('ADMIN_PIPELINE')  
    if admin_pipeline is None:
      self.P("admin_pipeline TEMPLATE not found in startup config. Defaulting to basecode.")
      admin_pipeline = ct.ADMIN_PIPELINE
    else:
      self.P("admin_pipeline TEMPLATE found in startup config: {}".format(list(admin_pipeline.keys())))
    # now check  (ct) defined admin pipelines to be contained in the property
    for k in ct.ADMIN_PIPELINE:
      if k not in admin_pipeline:
        self.P("  Mandatory `{}` not found in base admin pipeline TEMPLATE config. Adding...".format(k))
        admin_pipeline[k] = ct.ADMIN_PIPELINE[k]
      else:
        self.P(f'  Found `{k}` in admin pipeline config. Merging...')
        admin_pipeline[k] = {
          **ct.ADMIN_PIPELINE[k],
          **admin_pipeline[k],
        }
      # endif k not in admin_pipeline
    # endfor each mandatory pipeline
    
    for k in ct.ADMIN_PIPELINE_EXCLUSIONS:
      if k in admin_pipeline:
        self.P("  Excluding `{}` from admin pipeline config.".format(k))
        del admin_pipeline[k]

    self.P(f"Final list of plugins for admin pipeline: {list(admin_pipeline.keys())}")
    self.__admin_pipeline = admin_pipeline
    return
  
  @property
  def admin_pipeline_template(self):
    return self.__admin_pipeline
  
  @property
  def e2_id(self):
    return self.cfg_eeid


  @property
  def e2_address(self):
    addr = None
    if self._blockchain_manager is not None:
      addr = self._blockchain_manager.address
    return addr
  
  @property
  def eth_address(self):
    addr = None
    if self._blockchain_manager is not None:
      addr = self._blockchain_manager.eth_address
    return addr  
  
  @property
  def whitelist(self):
    """ Will return the whitelist of the blockchain manager (if it exists) with the addresses of the allowed nodes and no prefixes"""
    lst_whitelist = []
    if self._blockchain_manager is not None:
      lst_whitelist = self._blockchain_manager.whitelist
    return lst_whitelist
  
  @property
  def whitelist_full(self):
    """ Will return the whitelist of the blockchain manager (if it exists) with the addresses of the allowed nodes and prefixes"""
    lst_whitelist = []
    if self._blockchain_manager is not None:
      lst_whitelist = self._blockchain_manager.whitelist
      lst_whitelist = [self._blockchain_manager._add_prefix(addr) for addr in lst_whitelist]
    return lst_whitelist
  
  @property
  def r1fs(self):
    return self._r1fs_engine

  @property
  def network_monitor(self):
    return self._network_monitor

  @property
  def netmon(self):
    return self.network_monitor

  @property
  def bc(self):
    if self._bc is None and self._blockchain_manager is not None:
      self._bc = BCWrapper(self._blockchain_manager, owner=self)
    return self._bc
  
  
  @property
  def r1fs_id(self):
    if self.r1fs is not None:
      return self.r1fs.ipfs_id
    return None
  
  
  @property
  def r1fs_started(self):
    if self.r1fs is not None:
      return self.r1fs.ipfs_started
    return False
  
  
  @property
  def r1fs_relay(self):
    if self.r1fs is not None:
      return self.r1fs.ipfs_relay
    return False
  
  
  @property
  def debug_r1fs(self):
    debug_r1fs = self.log.str_to_bool(
      self.config_data.get(
        'DEBUG_R1FS', 
        os.environ.get('EE_DEBUG_R1FS', False)
      )
    )
    return debug_r1fs
  
  
  @property
  def e2_addr(self):
    return self.e2_address
  
  
  @property
  def is_supervisor_node(self):
    return self.__is_supervisor_node
  
  @property
  def is_secured(self):
    return node_is_secured(self.config_data)
  
  @property
  def check_ram_on_shutdown(self):
    return self.config_data.get(ct.CONFIG_STARTUP_v2.CHECK_RAM_ON_SHUTDOWN, False)

  
  @property
  def cfg_blockchain_config(self):
    return self.config_data.get('BLOCKCHAIN_CONFIG', {})
  
  @property
  def main_loop_stop_log(self):
    return self.__main_loop_stoplog[-10:]
  
  @property
  def running_time(self):
    return self.log.get_time_until_now(ct.TIMER_APP)
  
  @property
  def cfg_hb_contains_pipelines(self):
    # HB_CONTAINS_PIPELINES is now obsolete
    val = os.environ.get(ct.HB_CONTAINS_PIPELINES_ENV_KEY, True)
    return str(val).lower() in ['true', 'yes', '1']

  @property
  def cfg_hb_contains_active_plugins(self):
    # HB_CONTAINS_ACTIVE_PLUGINS is now obsolete
    val = os.environ.get(ct.HB_CONTAINS_ACTIVE_PLUGINS_ENV_KEY, True)
    return str(val).lower() in ['true', 'yes', '1']
    
  
  @property
  def cfg_critical_restart_low_mem(self):
    return self.config_data.get('CRITICAL_RESTART_LOW_MEM', 0.20)


  @property
  def cfg_min_avail_mem_thr(self):
    return self.config_data.get('MIN_AVAIL_MEM_THR', 0.09)
  
  @property
  def cfg_min_avail_disk_size(self):
    return self.config_data.get('MIN_AVAIL_DISK_SIZE_GB', 10)
  
  @property
  def cfg_min_avail_disk_thr(self):
    return self.cfg_min_avail_disk_size

  
  @property
  def cfg_extended_timers_dump(self):
    return self.config_data.get('EXTENDED_TIMERS_DUMP', True)
  
  @property
  def cfg_reset_admin_pipeline(self):
    return self.config_data.get('RESET_ADMIN_PIPELINE', True)
  
  
  @property
  def cfg_timers_dump_interval(self):
    return self.config_data.get('TIMERS_DUMP_INTERVAL', 650)

  @property
  def cfg_eeid(self):
    _id = str(self.config_data.get(ct.CONFIG_STARTUP_v2.K_EE_ID, ''))
    if len(_id) > ct.EE_ALIAS_MAX_SIZE:
      self.P("WARNING: EE_ID '{}' is too long (max {} chars). It will be truncated to {}".format(
        _id, ct.EE_ALIAS_MAX_SIZE, _id[:ct.EE_ALIAS_MAX_SIZE]
      ))
      self.config_data[ct.CONFIG_STARTUP_v2.K_EE_ID] = _id[:ct.EE_ALIAS_MAX_SIZE]
    return self.config_data[ct.CONFIG_STARTUP_v2.K_EE_ID]

  @property
  def cfg_compress_heartbeat(self):
    return self.config_data.get('COMPRESS_HEARTBEAT', True)

  @property
  def cfg_config_retrieve(self):
    return self.config_data.get(ct.CONFIG_STARTUP_v2.K_CONFIG_RETRIEVE, [])

  @property
  def cfg_io_formatter(self):
    return self.config_data.get('IO_FORMATTER', '')

  @property
  def cfg_heartbeat_timers(self):
    return self.config_data.get('HEARTBEAT_TIMERS', False)

  @property
  def cfg_heartbeat_log(self):
    return self.config_data.get('HEARTBEAT_LOG', False)
  
  @property
  def cfg_app_seconds_heartbeat(self):
    return min(ct.MAX_SECONDS_HEARTBEAT, self.config_data.get(ct.SECONDS_HEARTBEAT, ct.DEFAULT_SECONDS_HEARTBEAT))

  @property
  def cfg_shutdown_no_streams(self):
    return self.config_data.get('SHUTDOWN_NO_STREAMS', False) 

  @property
  def cfg_main_loop_resolution(self):
    return self.config_data.get('MAIN_LOOP_RESOLUTION', 20)

  @property
  def cfg_work_offline(self):
    return self.config_data.get('WORK_OFFLINE', False)

  @property
  def cfg_sequential_streams(self):
    """
    if the "SEQUENTIAL_STREAMS" flag is activated, then DecentrAI will consume a stream at a time one by one;
    useful in testing mode when a chunk of streams are provided and one stream should be tested at a time.
    each stream must be finite and not reconnectable in order to let the following streams to be executed.
    """
    return self.config_data.get('SEQUENTIAL_STREAMS', False)

  @property
  def cfg_collect_telemetry(self):
    return self.config_data.get('COLLECT_TELEMETRY', False)

  @property
  def cfg_server_collector_timedelta(self):
    return self.config_data.get('SERVER_COLLECTOR_TIMEDELTA', None)

  @property
  def cfg_serving_environment(self):
    return self.config_data.get('SERVING_ENVIRONMENT', {})

  @property
  def cfg_capture_environment(self):
    return self.config_data.get('CAPTURE_ENVIRONMENT', {})

  @property
  def cfg_plugins_environment(self):
    return self.config_data.get('PLUGINS_ENVIRONMENT', {})

  @property
  def cfg_communication_environment(self):
    return self.config_data.get('COMMUNICATION_ENVIRONMENT', {})

  @property
  def cfg_plugins_on_threads(self):
    return self.config_data.get('PLUGINS_ON_THREADS', True)

  @property
  def cfg_admin_pipeline_async_dispatch(self):
    """Return whether admin-pipeline collection/dispatch is isolated.

    Returns
    -------
    bool
        `True` by default unless explicitly disabled in runtime config.
    """
    return self.config_data.get("ADMIN_PIPELINE_ASYNC_DISPATCH", True)

  @property
  def cfg_admin_pipeline_dispatch_poll_seconds(self):
    """Return the admin-pipeline collection polling interval.

    Returns
    -------
    float
        Polling interval in seconds.
    """
    return self.config_data.get("ADMIN_PIPELINE_DISPATCH_POLL_SECONDS", 0.05)

  @property
  def cfg_admin_pipeline_stall_warning_seconds(self):
    """Return the warning threshold for stalled admin-pipeline threads.

    Returns
    -------
    float
        Seconds without progress before a warning is emitted.
    """
    # Keep the collection and dispatcher lanes on the same operator-facing
    # stall threshold unless they are intentionally split later.
    return self.config_data.get(
      "ADMIN_PIPELINE_STALL_WARNING_SECONDS",
      max(1.0, 10 * self.cfg_admin_pipeline_dispatch_poll_seconds),
    )

  @property
  def cfg_default_email_config(self):
    return self.config_data.get('DEFAULT_EMAIL_CONFIG', None)

  @property
  def cfg_system_monitor(self):
    return self.config_data.get('SYSTEM_MONITOR', True)

  @property
  def avg_loop_timings(self):
    if len(self.loop_timings) > 0:
      return np.mean(self.loop_timings)
    return 0
  
  @property
  def real_main_loop_resolution(self):
    if len(self.loop_timings) > 0:
      return round(1 / np.mean(self.loop_timings), 1)
    return 0
  
  @property
  def in_process_serving(self):
    # default is in parallel
    # in-process only for debug purposes
    return self.cfg_serving_environment.get('SERVING_IN_PROCESS', False)
  
  @property
  def any_overloaded_business_plugins(self):
    return self._business_manager.any_overloaded_plugins
  
  @property
  def in_mlstop(self):
    return self.__main_loop_stopped
  
  
  def get_pipelines_view(self):
    self._ensure_runtime_secret_resolution_state()
    with self._runtime_config_lock:
      return deepcopy(list(self._current_dct_config_streams.values()))

  def _ensure_runtime_secret_resolution_state(self):
    """Initialize runtime-secret state for normal and lightweight test objects."""
    if not hasattr(self, "_runtime_dct_config_streams"):
      self._runtime_dct_config_streams = {}
    if not hasattr(self, "_runtime_config_lock"):
      self._runtime_config_lock = Lock()
    if not hasattr(self, "_runtime_secret_cache"):
      self._runtime_secret_cache = {}
    if not hasattr(self, "_runtime_secret_retry_state"):
      self._runtime_secret_retry_state = {}
    if not hasattr(self, "_blocked_startup_references"):
      self._blocked_startup_references = {}  # Bound warning state by the startup credential registry.
    if not hasattr(self, "_thread_runtime_secret_resolver"):
      self._thread_runtime_secret_resolver = None
    if not hasattr(self, "_runtime_secret_request_worker"):
      self._runtime_secret_request_worker = None
    if not hasattr(self, "_runtime_secret_request_outcome"):
      self._runtime_secret_request_outcome = None
    if not hasattr(self, "_runtime_secret_request_job_id"):
      self._runtime_secret_request_job_id = None
    return

  def _pipeline_uses_private_startup(self):
    """Determine whether pipelines keep startup credentials outside general interpolation.

    Parameters
    ----------
    None

    Returns
    -------
    bool
      Whether this node took its service credentials into private runtime storage.

    Examples
    --------
    >>> node._pipeline_uses_private_startup()  # doctest: +SKIP
    """
    credentials = get_dauth_credentials(getattr(self, "_app_shmem", None))
    return credentials is not None and credentials.private_startup_enabled

  def _build_runtime_pipeline_config(self, canonical_pipeline, secret_plugins=None):
    """Apply the node's startup credential policy when publishing a runtime pipeline.

    Parameters
    ----------
    canonical_pipeline : dict
      Persisted pipeline configuration.
    secret_plugins : object, optional
      Validated sparse tree of job-specific dAuth secrets.

    Returns
    -------
    dict
      Detached runtime configuration.

    Examples
    --------
    >>> node._build_runtime_pipeline_config({"NAME": "example"})  # doctest: +SKIP
    """
    def warn(name):
      marker = object()
      if self._blocked_startup_references.setdefault(name, marker) is marker:
        # Only the registered name is included. Reconciliation can revisit the same pipeline.
        self.P(f"Ignoring private startup credential reference ${name} outside a supported field.", color="y")

    return build_runtime_pipeline_config(
      canonical_pipeline, secret_plugins=secret_plugins,
      private_startup=self._pipeline_uses_private_startup(), on_blocked_reference=warn,
    )

  def _reconcile_runtime_streams(self, canonical_streams):
    """Publish immediately resolvable streams and prune stale secret state.

    Pipelines without dAuth placeholders are available immediately after local
    environment expansion. Placeholder-bearing pipelines are published only
    when their exact canonical version has a validated cached secret tree.
    """
    self._ensure_runtime_secret_resolution_state()
    canonical_streams = deepcopy(canonical_streams)
    with self._runtime_config_lock:
      if canonical_streams != self._current_dct_config_streams:
        return
      valid_cache_keys = set()
      runtime_streams = {}
      for pipeline_name, pipeline_config in canonical_streams.items():
        if not contains_dauth_secret_placeholder(pipeline_config):
          runtime_streams[pipeline_name] = self._build_runtime_pipeline_config(
            pipeline_config
          )
          continue

        try:
          cache_key = get_dauth_pipeline_identity(
            pipeline_name=pipeline_name,
            pipeline_config=pipeline_config,
          )
        except RuntimeSecretResolutionError:
          continue
        valid_cache_keys.add(cache_key)
        if cache_key not in self._runtime_secret_cache:
          continue
        try:
          runtime_streams[pipeline_name] = self._build_runtime_pipeline_config(
            canonical_pipeline=pipeline_config,
            secret_plugins=self._runtime_secret_cache[cache_key],
          )
        except RuntimeSecretResolutionError:
          self._runtime_secret_cache.pop(cache_key, None)

      self._runtime_secret_cache = {
        key: value
        for key, value in self._runtime_secret_cache.items()
        if key in valid_cache_keys
      }
      self._runtime_secret_retry_state = {
        key: value
        for key, value in self._runtime_secret_retry_state.items()
        if key in valid_cache_keys
      }
      self._runtime_dct_config_streams = runtime_streams
    return

  def _get_runtime_streams_snapshot(self):
    """Return a detached snapshot for BusinessManager consumption."""
    self._ensure_runtime_secret_resolution_state()
    with self._runtime_config_lock:
      return deepcopy(self._runtime_dct_config_streams)

  def _get_capture_streams_snapshot(self):
    """Return runtime-eligible streams without dAuth plugin plaintext."""
    self._ensure_runtime_secret_resolution_state()
    with self._runtime_config_lock:
      eligible_names = set(self._runtime_dct_config_streams)
      canonical_streams = deepcopy(self._current_dct_config_streams)
    options = {"private_startup": True} if self._pipeline_uses_private_startup() else {}
    return {
      name: build_capture_pipeline_config(config, **options)
      for name, config in canonical_streams.items()
      if name in eligible_names
    }

  def _get_admin_pipeline_runtime_streams_snapshot(self):
    """Return the runtime-only admin pipeline snapshot when available."""
    runtime_streams = self._get_runtime_streams_snapshot()
    if ct.CONST_ADMIN_PIPELINE_NAME not in runtime_streams:
      return {}
    return {
      ct.CONST_ADMIN_PIPELINE_NAME:
        runtime_streams[ct.CONST_ADMIN_PIPELINE_NAME]
    }

  def _resolve_runtime_streams_once(self, now=None):
    """Attempt due dAuth resolutions once without blocking the main loop.

    Copies the current pipelines under ``_runtime_config_lock``, reconciles the runtime view with them and,
    for every pipeline with a dAuth secret placeholder that is neither cached nor waiting for its retry
    time, fetches the secret bundle and stores the runtime pipeline if that pipeline is still unchanged. A
    failed resolution withholds the pipeline and, while it is unchanged, schedules a retry with exponential
    back-off.

    The resolver thread calls this in a loop, sleeping ``RUNTIME_SECRET_RESOLVER_POLL_SECONDS`` (0.25 s)
    between calls. When the last full pass finished on the same pipelines dict object and left nothing
    pending (no retry wait, no failed resolution), the pass returns 0 at once. Otherwise every pass
    deep-copies and reconciles all pipelines, mostly while holding the lock that the main-loop and
    admin-collector snapshots also need.

    Parameters
    ----------
    now : float or None, optional
      Time override used by focused retry tests.

    Returns
    -------
    int
      Number of pipeline versions resolved during this pass (0 when the pass was skipped).

    Notes
    -----
    A versioned pipeline with no secret revision is withheld and retried like a dAuth refusal. The pass
    catches the validation error and retries at intervals of up to 300 seconds.

    Object identity is a safe "nothing changed" test because ``choose_current_running_streams``, the only
    code that replaces the dict after ``__init__``, assigns a new dict whenever any pipeline differs. A side
    effect: ``$EE_*`` references are no longer re-expanded every 0.25 s while the config is unchanged, so an
    ``EE_*`` variable changed at runtime is picked up by the next full pass (a pipeline change or pending
    work), not within 0.25 s.

    The retry wait doubles from 1 s. It stops at ``RUNTIME_SECRET_RETRY_MAX_SECONDS`` (30 s) for a failure
    that can pass by itself (an unavailable service, a timeout) and at
    ``RUNTIME_SECRET_REFUSED_RETRY_MAX_SECONDS`` (300 s) for a ``ValueError``. That is a request dAuth refused
    as not retryable, and also every answer that cannot be used as it is: an HTTP 401 or 403, a text that is
    not valid JSON, a signature that is not valid or not a registered oracle's, a nonce that does not match, a
    refusal without retryability information, or a bundle that does not fit the pipeline. Before, such a
    request was sent again every 30 s for good, per withheld pipeline. A changed pipeline or a node restart
    asks again at once; a pipeline whose refusal came from a passing fault on the answering side recovers
    at most 300 s after the fault ends.

    Examples
    --------
    >>> eng._resolve_runtime_streams_once()   # new dict holding one pipeline whose secrets resolve
    1
    >>> eng._resolve_runtime_streams_once()   # same dict, nothing pending: the pass is skipped
    0
    """
    self._ensure_runtime_secret_resolution_state()
    fixed_now = now is not None
    now = time() if now is None else now
    with self._runtime_config_lock:
      # Keep a reference to the dict itself (not a copy): its identity is what marks it as settled at the
      # end of this pass.
      current_streams = self._current_dct_config_streams
      # choose_current_running_streams replaces this dict only when a pipeline changes, so an
      # unchanged dict with nothing pending needs no copy, reconcile or placeholder walk.
      if current_streams is self._runtime_secret_settled_streams:
        # Skip the whole pass: 0 pipelines resolved, and the lock is released at once.
        return 0
      # Reached only for a new dict or one with work pending: copy it as before; the loop below then works
      # on the copy and makes its dAuth requests without holding the lock.
      canonical_streams = deepcopy(current_streams)
    self._reconcile_runtime_streams(canonical_streams)

    resolved_count = 0
    # Becomes True when any pipeline still needs a later pass (retry wait or failed resolution); only a pass
    # that ends with it False may mark this dict as settled.
    pending = False
    for pipeline_name, pipeline_config in canonical_streams.items():
      if not contains_dauth_secret_placeholder(pipeline_config):
        continue
      try:
        cache_key = get_dauth_pipeline_identity(
          pipeline_name=pipeline_name,
          pipeline_config=pipeline_config,
        )
      except RuntimeSecretResolutionError:
        continue

      with self._runtime_config_lock:
        if cache_key in self._runtime_secret_cache:
          continue
        retry_state = self._runtime_secret_retry_state.get(cache_key, {})
        if now < retry_state.get("next_retry", 0):
          # Still waiting for its retry time: a later pass must run even if the dict does not change.
          pending = True
          continue

      job_id = cache_key[1]
      try:
        specs = pipeline_config.get(ct.CONFIG_STREAM.DEEPLOY_SPECS, {})
        revision = specs.get("secret_revision")
        if revision is None and ("secret_revision" in specs or specs.get("revision", 0) != 0
                                 or pipeline_config.get(OPERATION_KEY) is not None):
          raise ValueError("Versioned pipeline requires a secret revision.")
        response = self._fetch_dauth_job_secret_bundle(
          job_id, **({"revision": revision} if revision is not None else {}),
        )
        secret_plugins = extract_dauth_plugins_secret_tree(
          response=response,
          expected_job_id=job_id,
        )
        runtime_pipeline = self._build_runtime_pipeline_config(
          canonical_pipeline=pipeline_config,
          secret_plugins=secret_plugins,
        )
      except Exception as exc:
        if vars(self).get("_Orchestrator__done", False):
          return resolved_count
        # Resolving this pipeline failed (fetch, revision check or build): a later pass must retry it, so
        # this dict must not be marked as settled.
        pending = True
        with self._runtime_config_lock:
          current_pipeline = self._current_dct_config_streams.get(pipeline_name)
          if current_pipeline != pipeline_config:
            continue
          attempt = retry_state.get("attempt", 0) + 1
          # A ValueError is a refusal dAuth marked as not retryable, an answer that is not authorized or not
          # valid, or a bundle that does not fit the pipeline: the same request gets the same result, so its
          # wait keeps doubling up to 300 s. Before, it was sent again every 30 s for good.
          refused = isinstance(exc, ValueError)
          # Doubling up to 2**10 s, above both limits; it was 2**5, just above the 30 s limit.
          exponent = min(attempt - 1, 10)
          # 1, 2, 4 ... s up to the limit of the failure's kind: 300 s after a refusal, 30 s after any other.
          delay = min(2 ** exponent, RUNTIME_SECRET_REFUSED_RETRY_MAX_SECONDS if refused else RUNTIME_SECRET_RETRY_MAX_SECONDS)
          failure_time = now if fixed_now else time()
          self._runtime_secret_retry_state[cache_key] = {
            "attempt": attempt,
            "next_retry": failure_time + delay,
          }
          self._runtime_dct_config_streams.pop(pipeline_name, None)
        if isinstance(exc, (ValueError, RuntimeSecretResolutionError)):
          lifecycle = getattr(self, "_app_shmem", {}).get(SERVICE_KEY)
          if lifecycle is not None:
            lifecycle.fail(pipeline_config, code="SECRET_RESOLUTION_FAILED")
        error_detail = (
          str(exc)
          if isinstance(exc, RuntimeSecretResolutionError)
          else type(exc).__name__
        )
        if refused:
          # The line says why this pipeline's retries slow down: the type name alone does not.
          error_detail += " (refused by dAuth, or an answer that cannot be used)"
        self.P(
          "Withholding pipeline '{}' while dAuth secrets are unresolved "
          "(job {}, retry in {}s): {}".format(
            pipeline_name,
            job_id,
            delay,
            error_detail,
          ),
          color='y',
        )
        continue

      with self._runtime_config_lock:
        current_pipeline = self._current_dct_config_streams.get(pipeline_name)
        if current_pipeline != pipeline_config:
          continue
        self._runtime_secret_cache[cache_key] = secret_plugins
        self._runtime_secret_retry_state.pop(cache_key, None)
        self._runtime_dct_config_streams[pipeline_name] = runtime_pipeline
      resolved_count += 1
    # Remember the dict only when nothing is left to do, so the next passes on it return at once; with work
    # pending, clear the mark so the next pass runs in full.
    self._runtime_secret_settled_streams = None if pending else current_streams
    return resolved_count

  def _fetch_dauth_job_secret_bundle(self, job_id, revision=None):
    """Fetch one bundle behind a hard resolver deadline and shutdown check."""
    self._ensure_runtime_secret_resolution_state()
    existing_worker = self._runtime_secret_request_worker
    if existing_worker is not None:
      if existing_worker.is_alive():
        raise TimeoutError("A dAuth secret request is still in progress.")
      outcome = self._runtime_secret_request_outcome or {}
      completed_job_id = self._runtime_secret_request_job_id
      self._runtime_secret_request_worker = None
      self._runtime_secret_request_outcome = None
      self._runtime_secret_request_job_id = None
      if completed_job_id == (str(job_id), revision):
        if "error" in outcome:
          raise outcome["error"]
        if "response" in outcome:
          return outcome["response"]

    outcome = {}

    def fetch():
      try:
        outcome["response"] = self.blockchain_manager.get_dauth_job_secret_bundle(
          job_id=job_id,
          request_timeout=RUNTIME_SECRET_REQUEST_TIMEOUT,
          **({"revision": revision} if revision is not None else {}),
        )
      except Exception as exc:
        outcome["error"] = exc

    worker = Thread(
      target=fetch,
      name=ct.THREADS_PREFIX + 'runtime_secret_request',
      daemon=True,
    )
    self._runtime_secret_request_worker = worker
    self._runtime_secret_request_outcome = outcome
    self._runtime_secret_request_job_id = (str(job_id), revision)
    worker.start()
    deadline = monotonic() + RUNTIME_SECRET_REQUEST_DEADLINE_SECONDS
    while worker.is_alive():
      if vars(self).get("_Orchestrator__done", False):
        raise RuntimeError("Runtime secret resolver is shutting down.")
      remaining = deadline - monotonic()
      if remaining <= 0:
        raise TimeoutError("dAuth secret request exceeded its runtime deadline.")
      worker.join(timeout=min(RUNTIME_SECRET_RESOLVER_POLL_SECONDS, remaining))

    if "error" in outcome:
      self._runtime_secret_request_worker = None
      self._runtime_secret_request_outcome = None
      self._runtime_secret_request_job_id = None
      raise outcome["error"]
    if "response" not in outcome:
      self._runtime_secret_request_worker = None
      self._runtime_secret_request_outcome = None
      self._runtime_secret_request_job_id = None
      raise RuntimeError("dAuth secret request completed without a response.")
    response = outcome["response"]
    self._runtime_secret_request_worker = None
    self._runtime_secret_request_outcome = None
    self._runtime_secret_request_job_id = None
    return response

  def runtime_secret_resolution_loop(self):
    """Resolve dAuth placeholders asynchronously until orchestrator shutdown."""
    while not self.__done:
      try:
        self._resolve_runtime_streams_once()
      except Exception:
        self.P(
          "Unexpected runtime secret resolver failure:\n{}".format(
            traceback.format_exc()
          ),
          color='r',
        )
      sleep(RUNTIME_SECRET_RESOLVER_POLL_SECONDS)
    return

  def _start_runtime_secret_resolver_thread(self):
    """Start the single runtime-secret resolver daemon when it is not alive."""
    self._ensure_runtime_secret_resolution_state()
    if (
      self._thread_runtime_secret_resolver is not None
      and self._thread_runtime_secret_resolver.is_alive()
    ):
      return
    self._thread_runtime_secret_resolver = Thread(
      target=self.runtime_secret_resolution_loop,
      args=(),
      name=ct.THREADS_PREFIX + 'runtime_secret_resolver',
      daemon=True,
    )
    self._thread_runtime_secret_resolver.start()
    return
  
  def get_node_running_time(self):
    return self.running_time

  def get_overloaded_business_plugins(self):
    return self._business_manager.get_overloaded_plugins()
    
  
  def check_shutdown_on_missing_streams(self):
    return self.cfg_shutdown_no_streams and not bool(self._config_manager.dct_config_streams)
  

  def _stop(self):    
    self.__done = True
    _thread_async_comm = vars(self).get('_thread_async_comm')
    if _thread_async_comm is not None and _thread_async_comm.is_alive():
      join_timeout = min(10.0, max(5.0, 4 * self.cfg_admin_pipeline_dispatch_poll_seconds))
      _thread_async_comm.join(timeout=join_timeout)
      if _thread_async_comm.is_alive():
        self.P(
          "Asynchronous communication thread did not stop after {:.1f}s; continuing shutdown.".format(join_timeout),
          color='r',
        )
      else:
        self.P("Asynchronous communication thread joined.", color='y')
    _thread_runtime_secret_resolver = vars(self).get('_thread_runtime_secret_resolver')
    if (
      _thread_runtime_secret_resolver is not None
      and _thread_runtime_secret_resolver.is_alive()
    ):
      join_timeout = RUNTIME_SECRET_SHUTDOWN_JOIN_SECONDS
      _thread_runtime_secret_resolver.join(timeout=join_timeout)
      if _thread_runtime_secret_resolver.is_alive():
        self.P(
          "Runtime secret resolver thread did not stop after {:.1f}s; continuing shutdown.".format(
            join_timeout
          ),
          color='r',
        )
      else:
        self.P("Runtime secret resolver thread joined.", color='y')
    _runtime_secret_request_worker = vars(self).get('_runtime_secret_request_worker')
    if (
      _runtime_secret_request_worker is not None
      and _runtime_secret_request_worker.is_alive()
    ):
      _runtime_secret_request_worker.join(
        timeout=RUNTIME_SECRET_REQUEST_JOIN_SECONDS
      )
      if _runtime_secret_request_worker.is_alive():
        self.P(
          "Runtime secret request worker did not stop after {:.1f}s; "
          "it cannot publish runtime state and will remain a daemon.".format(
            RUNTIME_SECRET_REQUEST_JOIN_SECONDS
          ),
          color='r',
        )
      else:
        self.P("Runtime secret request worker joined.", color='y')
    _thread_admin_pipeline_collect = vars(self).get('_thread_admin_pipeline_collect')
    if _thread_admin_pipeline_collect is not None and _thread_admin_pipeline_collect.is_alive():
      join_timeout = min(5.0, max(1.0, 4 * self.cfg_admin_pipeline_dispatch_poll_seconds))
      _thread_admin_pipeline_collect.join(timeout=join_timeout)
      if _thread_admin_pipeline_collect.is_alive():
        self.P(
          "Admin pipeline collection thread did not stop after {:.1f}s; continuing shutdown.".format(join_timeout),
          color='r',
        )
      else:
        self.P("Admin pipeline collection thread joined.", color='y')
    _thread_node_oracle_refresh = vars(self).get('_thread_node_oracle_refresh')
    if _thread_node_oracle_refresh is not None and _thread_node_oracle_refresh.is_alive():
      join_timeout = min(5.0, max(1.0, 4 * self.cfg_admin_pipeline_dispatch_poll_seconds))
      _thread_node_oracle_refresh.join(timeout=join_timeout)
      if _thread_node_oracle_refresh.is_alive():
        self.P(
          "Node oracle refresh thread did not stop after {:.1f}s; continuing shutdown.".format(join_timeout),
          color='r',
        )
      else:
        self.P("Node oracle refresh thread joined.", color='y')
    return

  def request_stop(self):
    """
    Ask the main loop to end in an orderly way.

    The loop leaves at its next check and closes as after a STOP command:
    SHUTDOWN-status heartbeat, then the managers and plugins are closed; the
    chain store saves its pending writes as it closes, and the
    network-monitor or epoch state is saved once more, starting as the
    first step of the close. During start-up no new dAuth round starts and the
    main loop is not entered. The method only sets a value, so a signal
    handler may call it.

    It is the target of the SIGTERM handler installed by the entrypoint. A
    container runtime stops the node with SIGTERM; with this method the node
    leaves through the normal shutdown path instead of being killed after the
    stop timeout, or of leaving through the error path, whose EXCEPTION-status
    heartbeat makes the other nodes' network monitors report it as
    PAST-EXCEPTION for the next hour.

    Returns
    -------
    None

    Notes
    -----
    A return code that is already set (for example by a command received
    earlier) is kept, so a SIGTERM never overrides an earlier decision.

    Examples
    --------
    >>> eng.request_stop()                       # no return code set yet
    >>> eng._return_code == ct.CODE_SHUTDOWN
    True
    """
    if self._return_code is None:
      # Only a plain assignment, safe inside a signal handler. The main loop reads _return_code near the end
      # of each lap (after the stage it is in finishes), breaks, and its finally runs close_main_loop(),
      # which sends the SHUTDOWN heartbeat.
      self._return_code = ct.CODE_SHUTDOWN
    return

  def _maybe_gracefull_stop(self):
    """
    First step of an orderly close: send the SHUTDOWN-status heartbeat, then stop the orchestrator's threads.

    Does nothing when a shutdown or exception stop already ran. Otherwise it sets the shutdown return code,
    queues a full SHUTDOWN heartbeat with the log, waits until the heartbeat communicator's thread has taken it
    (5 s at most), and joins the orchestrator's own threads (``_stop``).

    Returns
    -------
    None

    Notes
    -----
    Before, a fixed 5 s sleep followed the heartbeat at every stop: half of the 10 s that Docker and Podman
    allow for a stop by default, a quarter of a 20 s limit. The communicator thread takes the heartbeat from the
    queue within one lap when its previous message was delivered, and sends it in that lap when it has its
    connection, so the wait now normally ends within a tenth of a second. It lasts the 5 s when the thread does
    not take the heartbeat because it still holds an earlier message it could not send; then one red line says
    so. A heartbeat the thread took without a connection is held, not sent: the wait ends at once, and the
    heartbeat is lost with no line if the communicators stop before the connection is back.

    Examples
    --------
    >>> self._maybe_gracefull_stop()   # Orchestrator.close_main_loop(), and the logger's close callback
    """
    if self._in_shutdown:
      return
    self._in_shutdown = True
    self.P('Shutting down. Sending shutdown status heartbeat...', color='y')
    self._return_code = ct.CODE_SHUTDOWN
    self._maybe_send_heartbeat(
      status=ct.DEVICE_STATUS_SHUTDOWN,
      full_info=True, send_log=True, force=True,
    )
    # Wait until the heartbeat communicator's thread took the SHUTDOWN heartbeat from its queue (a stopped
    # communicator discards what is still queued), at most the 5 s the fixed sleep here always took.
    self._comm_manager.wait_heartbeats_sent(timeout=5)
    self._stop()
    return

  def _maybe_exception_stop(self):
    if self._in_shutdown:
      return
    self._in_shutdown = True
    self.P('Exception shutdown. Trying to send exception status heartbeat...', color='y')
    # send shutdown heartbeat message
    self._maybe_send_heartbeat(
      status=ct.DEVICE_STATUS_EXCEPTION,
      full_info=True, send_log=True, force=True,
    )
    # TODO: implement queue empty wait instead of sleep
    sleep(5)
    self._stop()
    return
  
  
  def save_config_pipeline_instance(self, pipeline_name, signature, instance_id, config_data, **kwargs):
    if self._config_manager is not None:
      self._config_manager.save_instance_modifications(
        pipeline_name=pipeline_name,
        signature=signature,
        instance_id=instance_id,
        config=config_data,
        **kwargs,
      )
    return
  
  
  def save_config_pipeline(self, pipeline_name, config_data, **kwargs):
    if self._config_manager is not None:
      self._config_manager.save_pipeline_modifications(
        pipeline_name=pipeline_name,
        pipeline_config=config_data,
        **kwargs,
      )
    return


  def _get_mean_loop_freq(self):
    """
    Return the mean main-loop rate in Hz, capped at the configured MAIN_LOOP_RESOLUTION.

    This is the MAIN_LOOP_RESOLUTION_CALLBACK that plugins read on every lap they run: a plugin's target
    lap rate is at least three times this value. The value comes from a numpy mean over the main-loop timer
    laps, and a plugin thread typically asks for it 20-40 times a second, so the result is recomputed only
    once the cached value is a second old (monotonic clock) and the cached value is returned in between.

    Returns
    -------
    float or int
      ``min(cfg_main_loop_resolution, 1 / mean main-loop time)``; a mean of 0 is treated as 1 ms. Before
      the first timed main-loop lap the timer mean is -1, so the result is -1.0.

    Notes
    -----
    The main-loop mean moves slowly, so a lag of up to one second in the plugins' minimum lap rate is
    harmless. The monotonic clock keeps the cache correct when the wall clock is changed.

    Examples
    --------
    >>> rate = eng._get_mean_loop_freq()          # computed and cached
    >>> rate == eng._get_mean_loop_freq()         # within 1 s: the cached value
    True
    """
    # Plugins call this on every lap they run; it is a mean over the last main-loop laps,
    # so recomputing it (numpy over a deque) more than once a second buys nothing.
    cached = self._mean_loop_freq_cache
    if cached is not None and monotonic() - cached[0] < 1:
      # Less than a second old: hand back the cached rate without the numpy timer mean.
      return cached[1]
    main_loop_time = self.log.get_timer_mean(self._main_loop_timer_name)
    ml_time = 1e-3 if main_loop_time == 0 else main_loop_time
    result = min(self.cfg_main_loop_resolution, 1 / ml_time)
    # Store the new rate with its time so the calls of the next second reuse it.
    self._mean_loop_freq_cache = (monotonic(), result)
    return result

  def _get_last_timing(self):
    if len(self.loop_timings) > 0:
      return self.loop_timings[-1]
    return -1

  def _maybe_send_node_status(self):
    node_main_loop_time = self.log.get_timer_mean(self._main_loop_timer_name)
    uptime = self.running_time
    # wait 5 minutes from the start of the box in order to send abnormal functioning
    max_loop_time_threshold = 1.85
    warmup_time = 5 * 60
    warning_resend = 60 * 60 * 1 
    can_send = self._last_node_status_warning is None or (time() - self._last_node_status_warning) > warning_resend
    if node_main_loop_time > max_loop_time_threshold and uptime > warmup_time and can_send:
      str_msg = "WARNING: main loop time above {:.2f}s in EE '{}': loop time is {:.2f}".format(
        max_loop_time_threshold, self.cfg_eeid, node_main_loop_time,
      )
      self._create_notification(
        notif=ct.STATUS_TYPE.STATUS_ABNORMAL_FUNCTIONING,
        msg=str_msg,
      )
      self._last_node_status_warning = time()
    #endif
    return
  
  def _maybe_send_inprocess_status(self):
    delay_periodic = 3600 # send every 1 hour
    if self.in_process_serving:
      last_timer = vars(self).get('_warning_inprocess_timer')      
      should_send = last_timer is None or (time() - last_timer) > delay_periodic
      if should_send:
        msg = "WARNING: '{}' uses in-process serving. This behaviour is debug-only and should not be enabled!".format(
          self.cfg_eeid,
        )
        self.P('*' * 80, color='r')
        self.P(msg, color='r')
        self.P('*' * 80, color='r')
        self._create_notification(
          notif=ct.NOTIFICATION_TYPE.STATUS_NORMAL, 
          msg=msg,
          displayed=True,
        )
        self._warning_inprocess_timer = time()
    #endif warning serving-in-process
    return
  
  def _maybe_send_periodic_notifications(self):
    """
    This method prepares various periodic notifications such as debug/config warnings
    and other similar notifications
    """
    # Perioding notifications 
    self._maybe_send_node_status()
    self._maybe_send_inprocess_status()
    #
    return
  
  
  def _check_for_other_issues(self):
    if self._serving_manager is not None:
      self._serving_manager.check_blocked_inprocess_servers()
    if self._business_manager is not None:
      self._business_manager.maybe_stop_finished_plugins()    
      self._payloads_count_queue.append(self._business_manager.get_total_payload_count())
    return
  
  
  def __log_main_loop_stop(self, end=None):
    cnt = self.__main_loop_stopped_count
    start = self.__main_loop_stopped_time      
    elapsed = (end if end is not None else time()) - start
    dct_info = {
      'NR'          : cnt,
      'FROM_START'  : self.log.elapsed_to_str(self.running_time, show_days=False),
      'WHEN'        : self.log.time_to_str(start),
      'STOP_STAGE'  : self.__main_loop_stop_at_stage,
      'CURR_STAGE'  : self.__loop_stage,
      'LAST_CHANGE' : self.__main_loop_last_stage_change,
      'RESUME'      : None if end is None else self.log.time_to_str(end),
      'DURATION'    : self.log.elapsed_to_str(elapsed, show_days=False),
      'ITER'        : self._main_loop_counts['ITER'],
    }
    if end is None:
      already_added = False
      for _log in self.__main_loop_stoplog:
        if _log['WHEN'] == dct_info['WHEN']:
          already_added = True
      if not already_added:
        self.__main_loop_stoplog.append(dct_info)
    else:
      if self.__main_loop_stoplog[-1]['WHEN'] == dct_info['WHEN']:
        self.__main_loop_stoplog[-1] = dct_info
    return
    
  def __get_system_version(self):
    well_defined_versions = [v for v in [__APP_VER__, __CORE_VER__, self.log.version] if v is not None]
    versions = '/'.join(['{}' for _ in well_defined_versions])
    versions = versions.format(*well_defined_versions)
    return "v{}".format(versions)


  def _maybe_send_heartbeat(self, status=None, full_info=True, send_log=False, force=False, initiator_id=None, session_id=None, **kwargs):
    """
    Send a heartbeat when one is due, and watch the main loop for a stop.

    A heartbeat is due when ``APP_SECONDS_HEARTBEAT`` have passed since the last one, or when forced. The
    status is read from the application monitor and handed to the communication manager, unless the main loop
    is in a dangerous stop. Then the lap counter is compared with its value at the previous heartbeat: an
    unchanged counter is a stop of the main loop (logged, with a notification), a counter that moved after a
    stop is the resume (logged, with a notification).

    Parameters
    ----------
    status : str, optional
      Status text of the heartbeat (for example the shutdown status). Default None.
    full_info : bool, optional
      Whether the heartbeat carries the full status. Default True.
    send_log : bool, optional
      Whether the heartbeat carries the node log. Default False.
    force : bool, optional
      Send now, whatever the time since the last heartbeat. Default False.
    initiator_id : str, optional
      Who asked for this heartbeat, written into it. Default None.
    session_id : str, optional
      Session of the request; not used here. Default None.
    **kwargs
      Ignored.

    Returns
    -------
    None

    Notes
    -----
    A stop is dangerous when the stage the loop is in says so (``set_loop_stage``): its lines are labelled
    "WARNING:", its notification is an alert, and heartbeats are withheld while it lasts and at the resume.
    One stop is not: the one every start makes. Before its first lap the main thread loads the admin plugins
    for 10 s to a minute, the lap counter stays at 0, and the plugin loading marks its stages as dangerous. So
    every start raised a false alert and withheld one or more heartbeats, which other nodes saw as a gap.
    A stop on lap counter 0 is now the normal start as long as at most ``MLSTOP_STARTUP_GRACE`` seconds (600)
    have passed since the node's first heartbeat; past that, the start is taken as hung and the stop is
    dangerous again. The lap counter of the stop is the one the previous heartbeat saw, so the resume of a
    start-up stop is judged as that stop was, not by the laps made since.

    The grace is counted from the first heartbeat and not from the process start: the first heartbeat comes
    after the start-up dAuth wait, which lasts about 900 s when no dAuth round brings variables. Counted from
    the process start, a node that waited more than 600 s for dAuth had no grace left, and its start raised
    the false alert and withheld heartbeats as before.

    Examples
    --------
    >>> self._maybe_send_heartbeat(status=None, full_info=True, send_log=False)   # the communication thread
    >>> self._maybe_send_heartbeat(status=ct.DEVICE_STATUS_SHUTDOWN, send_log=True, force=True)
    """
    
    if self._comm_manager is None:
      self.P("Cannont send heartbeat due to incomplete startup!")
      return
    
    if self._should_send_initial_log and not self._initial_log_sent:
      send_log = True
      force = True
      full_info = True
      
    elapsed_hb = time() - self._last_heartbeat
    if (elapsed_hb > self.cfg_app_seconds_heartbeat) or force:
      hb_prep_start = time()
      self._last_heartbeat = time()
      
      # START: internal node status & other functionality checks
      self._maybe_send_periodic_notifications()
      self._check_for_other_issues() # maybe inprocess issues or other stuff
      # now prepare status info
      hb_payload = self._app_monitor.get_status(
        status=status, full=full_info, send_log=send_log,
      )
      whitelist = hb_payload.get(ct.HB.EE_WHITELIST, [])
      nr_allowed = len(whitelist)
      # END: internal checks
      
      ## debug
      if False:
        if send_log:
          devicelog = hb_payload.get(ct.HB.DEVICE_LOG, [])
          msg = "MIME-Version: 1.0\nContent-Type: text/html\n\n<pre>"+"\n".join(
            devicelog
            ) + "\n\n</pre>"        
          self.P("Creating payload...", color='error')
          self._create_mail_payload(
            subject="'{}' full log".format(self.cfg_eeid), message=msg,
          )
      ## end debug
      
      hb_payload[ct.HB.INITIATOR_ID] = initiator_id
      n_inferences = hb_payload[ct.HB.NR_INFERENCES]
      n_comms = hb_payload[ct.HB.NR_PAYLOADS]
      n_upstream = hb_payload[ct.HB.NR_STREAMS_DATA]
      main_loop_iter = self._main_loop_counts['ITER']
      
      # TODO: add in payload upload-URL & upload date-time ???
      
      if self._last_checked_main_loop_iter is None:
        # The node's first heartbeat (no heartbeat has compared the lap counter yet): the start-up grace is
        # counted from here. Counted from the process start, a dAuth wait of more than 600 s before this
        # point used it up.
        self._first_heartbeat_time = time()
      # Whether a stop of the main loop counts as dangerous at this heartbeat. As before, the stage decides;
      # except a stop on lap counter 0 (the counter the previous heartbeat saw: the first lap has not begun,
      # the admin plugins are being loaded), which is the normal start until the grace has passed. Before, every
      # start was an alert and withheld heartbeats. A lap counter of 0 means a heartbeat already ran, so the
      # time of the first one is set when it is read.
      mlstop_dangerous = self.__is_mlstop_dangerous and (self._last_checked_main_loop_iter != 0 or (
        time() - self._first_heartbeat_time > MLSTOP_STARTUP_GRACE))
      # The same decision as before, on the value above.
      if not self.in_mlstop or (self.in_mlstop and (not mlstop_dangerous)):
        # send HB only if not stopped or if stopped but NOT dangerous
        hb_prep_time = time() - hb_prep_start
        if True:
          self.P("Heartbeat preparation took {:.3f}s".format(hb_prep_time))
        self._comm_manager.send(data=hb_payload, event_type=ct.HEARTBEAT)
        if self._comm_manager.should_register_local_self_heartbeat:
          local_hb_payload = {
            ct.EE_ADDR: self.e2_address,
            ct.EE_ID: self.cfg_eeid,
            ct.PAYLOAD_DATA.EE_EVENT_TYPE: ct.HEARTBEAT,
            **hb_payload,
          }
          self._network_monitor.register_local_heartbeat(addr=self.e2_address, data=local_hb_payload)
        hb_sent = True
      else:
        hb_sent = False
      
      # TODO: remove from here and move to comm where such messages should be
      #       monitored in terms of time
      
      self._heartbeat_counter += 1
      if force:
        if initiator_id is not None:
          str_forced = "REQUESTED by '{}' ".format(initiator_id)
        else:
          str_forced = 'FORCED '
      else:
        str_forced = ''

      # START test if same main loop iter
      if main_loop_iter == self._last_checked_main_loop_iter:
        if self.__main_loop_stopped_count == 0:
          self.__main_loop_stopped_count = 1
        if not self.__main_loop_stopped:
          self.__main_loop_stopped_time = time()
          self.__main_loop_stop_at_stage = self.__loop_stage
          self.__log_main_loop_stop()
        self.__main_loop_stopped = True
        stage_last_change = time() - self.__main_loop_last_stage_change
        timer, elapsed = self.log.get_opened_timer()
        msg = "{} MLSTOP @ {} from start, stage stop '{}', now '{}', {} stops so far, {:.0f}s since stop, {:.0f}s since last, timer `{}={:.1f}s`,(E2 loop avg/last time {:.1f}s/{:.1f}s)".format(
          # The label follows the decision above, so a start-up stop reads "Normal (start/stop)".
          "WARNING:" if mlstop_dangerous else "Normal (start/stop)",
          self.log.elapsed_to_str(self.running_time), 
          self.__main_loop_stop_at_stage, self.__loop_stage,
          self.__main_loop_stopped_count, time() - self.__main_loop_stopped_time, 
          stage_last_change, timer, elapsed, self.avg_loop_timings, self._get_last_timing()
        )
        self.P(msg, color='error' if mlstop_dangerous else 'r')
        self._create_notification(
          notif=ct.STATUS_TYPE.STATUS_ABNORMAL_FUNCTIONING, msg=msg,
          # An alert only for a dangerous stop: not for the stop every start makes.
          is_alert=mlstop_dangerous,
          displayed=True
        )
      elif self.__main_loop_stopped:
        self.__log_main_loop_stop(end=time())
        self.__main_loop_stopped = False
        msg = "{} main loop resumed after {:.0f}s from stage '{}', {} stop-resumes so far! (E2 loop avg/last {:.1f}s/{:.1f}s)".format(
          # The resume is labelled as its stop was.
          "WARNING:" if mlstop_dangerous else "Normal (start/stop)",
          time() - self.__main_loop_stopped_time, self.__main_loop_stop_at_stage,
          self.__main_loop_stopped_count, self.avg_loop_timings, self._get_last_timing()
        )
        self.__main_loop_stop_at_stage = None
        self.__main_loop_stopped_count += 1
        self.P(msg, color='error')
        self._create_notification(
          notif=ct.STATUS_TYPE.STATUS_ABNORMAL_FUNCTIONING, msg=msg,
          displayed=True
        )
      self._last_checked_main_loop_iter = main_loop_iter
      # END same loop iter


      if ((self._heartbeat_counter % 2) == 0 or self._heartbeat_counter == 1 or force):
        if hb_sent:
          # show log
          extra = "Total {}/{}/{} data/inf/send".format(
            n_upstream, n_inferences, n_comms,
          )
          summary_perf_info = self._app_monitor.get_summary_perf_info()
          hb_msg = "{} hb:{} {}{}{}itr {} ({} void), Hz: {}/{}, {:.1f} hrs, New.pl.: {}, {}, wl:{}".format(
            "'{}' {}".format(self.cfg_eeid, self.__get_system_version()),
            self._heartbeat_counter,
            "with full log " if send_log else "", "status:'{}' ".format(status) if status is not None else '',
            str_forced, main_loop_iter, self._main_loop_counts['VOID_ITER'], self.real_main_loop_resolution, self.cfg_main_loop_resolution,
            self.running_time / 3600, self._payloads_count_queue[-1] - self._payloads_count_queue[-2],
            # self._app_monitor.get_basic_perf_info(),
            summary_perf_info,
            nr_allowed,
          )
          if False:
            hb_msg = hb_msg + ', ' + extra
          self.P(hb_msg, color='g')        
        else:
          self.P("Heartbeat {} NOT sent!".format(self._heartbeat_counter), color='r')
        #endif hb was indeed sent or not
      #endif need to display info 
      
      if (not self._app_monitor.alert and (self._heartbeat_counter % 20) == 0) or not self._initial_log_sent:
        self._app_monitor.log_status()
      
      self._initial_log_sent = True
    #endif need to send heartbeat
    return
    
  
  def _maybe_send_startup_log(self):
    self._should_send_initial_log = True
    return


  def _maybe_delay_main_loop(self):
    """
    Pad the main-loop lap so that it lasts at least one cycle, then record the cycle time.

    The cycle is ``1 / MAIN_LOOP_RESOLUTION`` seconds, lengthened to the communication manager's mean
    loop time when that is longer and the node is not working offline. The thread sleeps once for the rest
    of the cycle, and at least 1 ms so it always yields. Before, it yielded 1 ms and then slept in 1 ms
    steps until the cycle ended; each step woke the main thread and asked for the GIL, about 600-900 times
    a second, for no work.

    Returns
    -------
    None

    Notes
    -----
    ``time.sleep`` and ``perf_counter`` both use the monotonic clock, so the cycle still ends at or after
    the wait time. On a lap that already overran its cycle the 1 ms yield is now included in
    ``loop_timings`` (about 1 ms more in the average loop timing).

    Examples
    --------
    With a 50 ms cycle and 10 ms already spent in the lap, the thread makes one 40 ms sleep; on a lap that
    took 60 ms it sleeps 1 ms.
    """
    self.log.start_timer('delay')
    wait_time = 1 / self.cfg_main_loop_resolution # max wait time
    current_cycle_time = perf_counter() - self._last_main_loop_pass_time # cycle time since last pass
    avg_comm_loop_timings = self._comm_manager.avg_comm_loop_timings
    if avg_comm_loop_timings is not None and avg_comm_loop_timings > wait_time and not self.cfg_work_offline:
      # increase wait time if need be
      wait_time = avg_comm_loop_timings 

    # Sleep once for the rest of the cycle (at least 1 ms, to yield) instead of in 1 ms
    # steps, each of which woke this thread and asked for the GIL.
    sleep(max(0.001, wait_time - current_cycle_time))
    # Measure the cycle again after the single sleep, so loop_timings records the real lap length.
    current_cycle_time = perf_counter() - self._last_main_loop_pass_time

    self.loop_timings.append(current_cycle_time) # done after time extension if needed
    self._last_main_loop_pass_time = perf_counter() # reset
    self.log.end_timer('delay')
    return

  def _get_capture_manager_notifications(self):
    return self._capture_manager.get_manager_notifications() + self._capture_manager.get_all_subalterns_notifications()

  def _get_business_manager_notifications(self):
    return self._business_manager.get_manager_notifications() + self._business_manager.get_all_subalterns_notifications()

  def _get_comm_manager_notifications(self):
    return self._comm_manager.get_manager_notifications() + self._comm_manager.get_all_subalterns_notifications()

  def _get_config_manager_notifications(self):
    return self._config_manager.get_manager_notifications() + self._config_manager.get_all_subalterns_notifications()

  def _get_serving_manager_notifications(self):
    return self._serving_manager.get_manager_notifications() + self._serving_manager.get_all_subalterns_notifications()

  def _get_io_formatter_manager_notifications(self):
    return self._io_formatter_manager.get_manager_notifications() + self._io_formatter_manager.get_all_subalterns_notifications()

  def _get_heavy_ops_manager_notifications(self):
    return self._heavy_ops_manager.get_manager_notifications() + self._heavy_ops_manager.get_all_subalterns_notifications()

  def _get_all_notifications(self):
    all_notifications = self.log.flatten_2d_list([
      self.get_notifications(),
      self._get_capture_manager_notifications(),
      self._get_business_manager_notifications(),
      self._get_comm_manager_notifications(),
      self._get_config_manager_notifications(),
      self._get_serving_manager_notifications(),
      self._get_io_formatter_manager_notifications(),
      self._get_heavy_ops_manager_notifications(),
      
      self._app_monitor.get_notifications(), # finally get notifications from app monitor
    ])
    return all_notifications

  def _handle_all_notifications(self, filter_emails=False):
    all_notifications = self._get_all_notifications()
    title_printed = False

    for notif in all_notifications:

      module = notif[ct.MODULE]
      module += ' (EE core v{})'.format(__CORE_VER__)
      # we add ver in notif info
      notif['INFO'] = 'EE app v{}, core v{}, SDK v{}, info text: '.format(__APP_VER__, __CORE_VER__, self.log.version) + str(notif['INFO'])
      notif_msg = 'EE core v{}: '.format(__CORE_VER__) + str(notif['NOTIFICATION'])
      
      notif_type = notif['NOTIFICATION_TYPE']
      notif_code = notif['NOTIFICATION_CODE']
      notif_tag = notif['NOTIFICATION_TAG']
      notif_info = notif['INFO']
      notif_stream_name = notif['STREAM_NAME']
      # TODO: change from `displayed` to `to_print` (1-displayed)
      notif_displayed = notif.get('DISPLAYED', False) or notif.get('PRINTED', False)
      color = 'm'
      is_email = False
      email_config = None

      if notif_type in [ct.STATUS_TYPE.STATUS_EXCEPTION, ct.STATUS_TYPE.STATUS_ABNORMAL_FUNCTIONING]:
        color = 'r'
        email_config = self.cfg_default_email_config
        self._create_mail_payload(
          subject="EE:'{}' exc. in `{}`: {}".format(self.cfg_eeid, module, notif_msg),
          message=notif_info,
          config=email_config,
        )
        is_email = True
      #endif

      if notif_type == ct.STATUS_TYPE.STATUS_EMAIL:
        subject = notif.get('_H_EMAIL_SUBJECT', None) or notif.get('EMAIL_SUBJECT', None) or "DecentrAI Notification in Module '{}'".format(module)
        message = notif.get('_H_EMAIL_MESSAGE', None) or notif.get('EMAIL_MESSAGE', None) or notif_msg
        email_config = notif.get('_H_EMAIL_CONFIG', None) or notif.get('EMAIL_CONFIG', None) or self.cfg_default_email_config
        self._create_mail_payload(
          subject=subject,
          message=message,
          config=email_config
        )
        is_email = True
      #endif

      str_notif = '[{}] TYPE:{} | CODE:{} | TAG: {} | EE: {} | STREAM: {} | EMAIL: {} | MSG: "{}" | INFO: {}'.format(
        module, notif_type, notif_code, notif_tag,
        self.cfg_eeid, notif_stream_name, 
        "Yes ({})".format("N/A" if email_config is None else "OK") if is_email else "No",
        notif_msg, notif_info,
      )
      if not notif_displayed:
        if not title_printed:
          self.P("===== Notifications =====", color='m')
          title_printed = True
        self.P("  NOTIF: {}".format(str_notif), color=color)
      #end not printed during collection
    #endfor each notification
    
    if filter_emails:
      server_notifications = list(filter(lambda x: x['NOTIFICATION_TYPE'] != ct.STATUS_TYPE.STATUS_EMAIL, all_notifications))
    else:
      server_notifications = list(all_notifications)      
    return server_notifications

  def _create_mail_payload(self, subject, message, config=None):
    if config is None:
      config = self.cfg_default_email_config
    self._non_business_payloads.append({
      '_H_SEND_EMAIL' : True,
      '_H_EMAIL_SUBJECT' : subject,
      '_H_EMAIL_MESSAGE' : message,
      '_H_EMAIL_CONFIG' : config,
    })
    return

  def close_main_loop(self):
    """
    Stop node managers, cancel pending R1FS relay retries and then stop the state saver.

    First asks the SerializationManager for the last run of the saves registered for the stop (the network
    monitor's status): each runs on its own thread while the node closes. Then sends the SHUTDOWN-status
    heartbeat, unless a shutdown or exception stop already ran. The order matters. Plugins close before the
    SerializationManager stops, so a plugin that saves on close (the chain store does) still makes that
    final save; the manager is stopped last: it waits, for at most 60 seconds in total, for the last runs and
    for the periodic saves that are being written at that moment (each save has its own thread).

    Returns
    -------
    None

    Notes
    -----
    Before, the last runs were started by the manager's stop, the last step here. A close can take longer
    than the time a host gives the node to stop, and such a stop then never reached them. Started first, a
    last run has the whole close to be written; what is recorded after it (a few seconds of heartbeats,
    until the communicators close) is not saved.

    Examples
    --------
    >>> self.close_main_loop()   # the ``finally`` of the main loop
    """
    self.P('Closing connections and stopping threads...', color='m')
    # First: the saves registered for the stop start their last run now, each on its own thread, and are
    # written while the rest closes. As the last step they were not reached by a stop the host cut short.
    SerializationManager.instance.start_last_saves()
    self._maybe_gracefull_stop()
    if self._comm_manager is not None:
      self._comm_manager.close()
    if self._business_manager is not None:
      self._business_manager.close()
    if self._serving_manager is not None:
      self._serving_manager.stop_all_servers()
    if self._capture_manager is not None:
      self._capture_manager.close()
    # Cancel SDK-owned retries after their clients have closed. Older SDKs have no shutdown hook.
    close_r1fs = getattr(getattr(self, "_r1fs_engine", None), "close", None)
    if callable(close_r1fs):
      close_r1fs()
    # Last step: let the state saves that are being written finish, among them the last runs started at the
    # top (the network monitor's status), at most 60 s for all of them, so the node does not exit in the
    # middle of one. Plugins that save on close made their final saves when they closed above.
    SerializationManager.instance.stop(timeout=60)
    return

  def refresh_business_plugins(self):
    """
    Main loop step:
      Calls the BusinessManager to start new plugins and kill the unused ones
    """
    self.__loop_stage = '2.bm.refresh.call_bm.update_streams'
    in_use_ai_engines = self._business_manager.update_streams(
      self._get_runtime_streams_snapshot()
    )
    return in_use_ai_engines

  def choose_current_running_streams(self):
    """
    This method takes the all the pipelines configs from ConfigManager to copies
    them to the Orchestrator active streams

    Returns
    -------
    None.

    """
    try:
      running_streams = self._get_running_streams_snapshot()
      if self._current_dct_config_streams != running_streams:
        self._ensure_runtime_secret_resolution_state()
        with self._runtime_config_lock:
          self._current_dct_config_streams = running_streams
          self._runtime_dct_config_streams = {}
        self._reconcile_runtime_streams(running_streams)
    except:
      msg = "CRITICAL error in `choose_current_running_streams`"      
      self.P(msg, color='r')
      self._create_notification(
        notif=ct.STATUS_TYPE.STATUS_EXCEPTION, 
        msg=msg, autocomplete_info=True,
        displayed=True,
      )
    # end try-except
    return

  def _get_running_streams_snapshot(self):
    """Return a thread-safe snapshot of currently configured streams.

    Returns
    -------
    dict
        Deep-copied stream configuration snapshot, respecting sequential-stream
        execution when enabled.
    """
    with self.log.managed_lock_resource(ct.LOCK_CMD):
      if self.cfg_sequential_streams:
        streams = list(self._config_manager.dct_config_streams.keys())
        if len(streams) > 0:
          stream_name = streams[0]
          return {stream_name: deepcopy(self._config_manager.dct_config_streams[stream_name])}
        return {}
      return deepcopy(self._config_manager.dct_config_streams)
    return

  def _get_admin_pipeline_running_streams_snapshot(self):
    """Return a capture-safe snapshot of the eligible admin pipeline only.

    Returns
    -------
    dict
        Detached single-entry snapshot, or an empty dict when the admin pipeline
        is absent from canonical configuration or is not runtime-eligible.

    Notes
    -----
    Eligibility and the canonical copy share the runtime configuration lock.
    Only the selected admin configuration is traversed, so this recurring lane
    does not copy or resolve unrelated pipelines. The existing capture builder
    resolves current environment references outside ``PLUGINS`` while preserving
    canonical plugin secret references; no snapshot is cached between calls.
    """
    self._ensure_runtime_secret_resolution_state()
    admin_name = ct.CONST_ADMIN_PIPELINE_NAME
    with self._runtime_config_lock:
      if (
        admin_name not in self._runtime_dct_config_streams
        or admin_name not in self._current_dct_config_streams
      ):
        return {}
      # Runtime values contain plugin plaintext; copy canonical state under the
      # same lock as eligibility, preserving even a present empty admin mapping.
      canonical_admin = deepcopy(self._current_dct_config_streams[admin_name])

    # Transform the detached copy outside the lock, using the same redaction
    # boundary as the all-stream capture path without traversing other streams.
    options = {"private_startup": True} if self._pipeline_uses_private_startup() else {}
    return {admin_name: build_capture_pipeline_config(canonical_admin, **options)}

  def collect_data(self):
    """
    Main loop step:
      Collects data from all streams
    """
    with self.__capture_manager_lock:
      # update the streams to know which captures are done
      self.__loop_stage = '4.collect.update_streams'
      self._capture_manager.update_streams(self._get_capture_streams_snapshot())
      
      self.__loop_stage = '4.collect.get_all_cap'
      excluded_stream_names = (
        {ct.CONST_ADMIN_PIPELINE_NAME}
        if self.cfg_admin_pipeline_async_dispatch
        else None
      )
      dct_captures = self._capture_manager.get_all_captured_data(
        excluded_stream_names=excluded_stream_names,
      )

      self.__loop_stage = '4.collect.add_data_info'
      self._app_monitor.add_data_info(val=len(dct_captures), stage=ct.NR_STREAMS_DATA)

      # after capturing, archive the streams that are completely finished (excluded those)    
      # that are keep-alive
      self.__loop_stage = '4.collect.get_finished_streams'
      finished_stream_names = self._capture_manager.get_finished_streams()
    
    self.__loop_stage = '4.collect.archive_streams'
    self._config_manager.archive_streams(finished_stream_names, initiator_id="SELF", session_id="MAIN_LOOP")
    
    if self.config_data.get('SEQUENTIAL_STREAMS', False) and len(finished_stream_names) > 0:
      self._reset_timers = True

    if len(dct_captures) == 0:
      self._main_loop_counts['VOID_ITER'] += 1

    return dct_captures

  def update_main_loop_data_handler(self, dct_captures):
    """
    Main loop step:
      Update the main loop data handler
    """
    self._data_handler.update(
      dct_captures=dct_captures,
      dct_instances_details=self._business_manager.dct_instances_details,
      dct_serving_processes_details=self._business_manager.dct_serving_processes_details,
    )
    return

  def append_captures_for_business_plugins(self):
    """
    Main loop step:
      Append captures to the corresponding plugins
    """
    self._data_handler.append_captures()
    return

  def dispatch_admin_pipeline_inputs(self, dct_business_inputs):
    """
    Main loop step:
      Queue `admin_pipeline` plugin inputs before the serving-gated wait path.

    Parameters
    ----------
    dct_business_inputs : dict
        Capture-derived business inputs keyed by admin plugin instance hash.

    Returns
    -------
    int
        Number of admin deliveries successfully queued.
    """
    return self._business_manager.dispatch_admin_pipeline_inputs(dct_business_inputs)

  def _start_admin_pipeline_collection_thread(self):
    """Start the isolated admin-pipeline collection thread.

    Returns
    -------
    None
        Creates and starts the daemon collection thread when needed.
    """
    if self._thread_admin_pipeline_collect is not None and self._thread_admin_pipeline_collect.is_alive():
      return

    now = time()
    self._admin_pipeline_collect_last_loop_ts = now
    self._admin_pipeline_collect_last_progress_ts = now
    self._admin_pipeline_collect_consecutive_failures = 0
    self._thread_admin_pipeline_collect = Thread(
      target=self.admin_pipeline_collection_loop,
      args=(),
      name=ct.THREADS_PREFIX + 'admin_pipeline_collect',
      daemon=True,
    )
    self._thread_admin_pipeline_collect.start()
    self.P("Started admin pipeline collection thread.", color='b')
    return

  def _ensure_admin_pipeline_collection_health(self):
    """Ensure the admin-pipeline collection thread is alive and progressing.

    Returns
    -------
    None
        Restarts the thread when missing/dead and emits throttled stall
        warnings when progress stops.
    """
    # This intentionally mirrors the business-manager dispatcher health checks,
    # but the collection lane has different state and no queue ownership, so we
    # keep the logic separate instead of forcing a shared abstraction now.
    if not self.cfg_admin_pipeline_async_dispatch or self.__done:
      return

    if self._thread_admin_pipeline_collect is None or not self._thread_admin_pipeline_collect.is_alive():
      self.P("Admin pipeline collection thread is not alive. Restarting.", color='y')
      self._start_admin_pipeline_collection_thread()
      return

    now = time()
    last_progress = self._admin_pipeline_collect_last_progress_ts or self._admin_pipeline_collect_last_loop_ts or now
    if (
      now - last_progress >= self.cfg_admin_pipeline_stall_warning_seconds and
      now - self._admin_pipeline_collect_last_warning_ts >= self.cfg_admin_pipeline_stall_warning_seconds
    ):
      self.P(
        "Admin pipeline collection thread appears stalled: no progress for {:.1f}s, consecutive_failures={}.".format(
          now - last_progress,
          self._admin_pipeline_collect_consecutive_failures,
        ),
        color='y',
      )
      self._admin_pipeline_collect_last_warning_ts = now
    return

  def _collect_admin_pipeline_inputs_once(self, running_streams=None):
    """Collect and enqueue one admin-pipeline input snapshot.

    The admin pipeline's capture is started when needed, its inputs are taken, built into one input per admin
    plugin instance the business manager knows, and queued for their plugins. While the business manager knows no
    admin instance yet (the admin bootstrap is still creating the plugins), the capture is started but its inputs
    are left in it: the bootstrap's own collection, or the next one after it, takes them.

    Parameters
    ----------
    running_streams : dict or None, optional
        Optional precomputed running-stream snapshot.

    Returns
    -------
    int
        Number of admin deliveries queued; 0 while no admin instance is known.

    Notes
    -----
    The collection thread starts before the admin bootstrap and runs every
    ``ADMIN_PIPELINE_DISPATCH_POLL_SECONDS``. Before, it took the capture's inputs from the start and, with no
    admin instance known, routed them nowhere, with no count and no log line: a node's first answers, such as
    the answers to the chain store's first resync request, sent while the last admin plugins were still being
    created (4 s on a node at 0.35 CPU), were lost. The capture keeps what arrives meanwhile in its own bounded
    queue; when that is full, the listener behind it drops its oldest messages, as at any other time.

    Examples
    --------
    >>> self._collect_admin_pipeline_inputs_once()   # during the admin bootstrap: nothing taken
    0
    >>> self._collect_admin_pipeline_inputs_once()   # after it: one delivery per admin plugin with inputs
    3
    """
    if not self.cfg_admin_pipeline_async_dispatch:
      return 0

    if running_streams is None:
      running_streams = self._get_admin_pipeline_running_streams_snapshot()
    if len(running_streams) == 0:
      return 0

    admin_stream_config = running_streams.get(ct.CONST_ADMIN_PIPELINE_NAME)
    if admin_stream_config is None:
      return 0

    with self.__capture_manager_lock:
      self._capture_manager.ensure_stream_capture(admin_stream_config, verbose=False)
      if not self._business_manager._admin_instance_hashes:
        # No admin instance known yet (the admin bootstrap is creating them): the inputs stay in the capture until
        # one is, instead of being taken and routed to no plugin.
        return 0
      dct_captures = self._capture_manager.get_single_stream_captured_data(
        ct.CONST_ADMIN_PIPELINE_NAME
      )

    dct_business_inputs = self._business_manager.build_admin_capture_inputs(dct_captures)
    return self.dispatch_admin_pipeline_inputs(dct_business_inputs=dct_business_inputs)

  def admin_pipeline_collection_loop(self):
    """Run the isolated admin-pipeline collection loop.

    Returns
    -------
    None
        Exits when the orchestrator shutdown flag is set.
    """
    while not self.__done:
      self._admin_pipeline_collect_last_loop_ts = time()
      try:
        self._collect_admin_pipeline_inputs_once()
        self._admin_pipeline_collect_last_progress_ts = time()
        self._admin_pipeline_collect_consecutive_failures = 0
      except Exception:
        self._admin_pipeline_collect_consecutive_failures += 1
        self.P("Exception in admin pipeline collection loop:\n{}".format(traceback.format_exc()), color='r')
      sleep(self.cfg_admin_pipeline_dispatch_poll_seconds)
    return

  def aggregate_collected_data_for_serving_manager(self):
    """
    Main loop step:
      Aggregates collected data to be passed to the ServingManager
    """
    dct_servers_inputs = self._data_handler.aggregate_for_inference()
    return dct_servers_inputs

  def maybe_start_serving_processes(self, warmup=False, in_use_ai_engines=None):
    """Start serving workers and refresh ownership during the main loop.

    A warmup starts workers without giving them a persistent business owner.

    Parameters
    ----------
    warmup : bool, optional
      Start the configured automatic warmups instead of business engines.
    in_use_ai_engines : set or None, optional
      Handles required by the current business instances. When supplied, close
      workers that opt in to immediate shutdown with no live owner.

    Returns
    -------
    None

    Examples
    --------
    >>> orchestrator.maybe_start_serving_processes(in_use_ai_engines=engines)
    """

    dct_serving_processes_startup_params = {}

    if warmup:
      auto_warmups = self.cfg_serving_environment.get('AUTO_WARMUPS', [])
      if isinstance(auto_warmups, list):
        dct_ai_engines = {x : {} for x in auto_warmups}
      else:
        dct_ai_engines = {k : v for k,v in auto_warmups.items()}
      if len(dct_ai_engines) > 0:
        self.P("Performing auto-warmup of AI Engines: {}".format(dct_ai_engines))
    else:
      dct_ai_engines = self._business_manager.dct_serving_processes_startup_params
    #endif

    for name, upstream_params in dct_ai_engines.items():
      # Use the same handle as inference, including any model instance ID.
      server_name = get_serving_process_given_ai_engine(ai_engine=name)
      # Only the collector timeout participates in startup; other engine PARAMS belong to inference.
      engine_idle_timeout = get_params_given_ai_engine(name).get(ct.SERVING.SERVER_COLLECTOR_TIMEDELTA)
      # Keep the existing startup order for consumers sharing an exact handle.
      dct_serving_processes_startup_params[server_name] = (upstream_params, engine_idle_timeout)

    for server_name, (upstream_params, engine_idle_timeout) in dct_serving_processes_startup_params.items():
      self.__loop_stage = '3.serving.start.' + str(server_name)
      self._serving_manager.maybe_start_server(
        server_name,
        upstream_config=upstream_params,
        inprocess=self.in_process_serving,
        engine_idle_timeout=engine_idle_timeout,
      )

    if not warmup:
      # Keep logical handles so changes in alias coverage are visible to the collector.
      live_handles = dct_serving_processes_startup_params if in_use_ai_engines is None else (
        get_serving_process_given_ai_engine(name) for name in in_use_ai_engines
      )
      self._serving_manager.set_live_servers(live_handles)
      if in_use_ai_engines is not None:
        # CLOSE_IF_UNUSED applies to physical workers with no current owner.
        for server_name in self._serving_manager.get_unused_server_names():
          self.__loop_stage = '3.serving.stop.' + str(server_name)
          self._serving_manager.maybe_stop_unused_server(server_name)
    return

  def run_serving_manager(self, dct_servers_inputs):
    """
    Main loop step:
      Inference step - all needed serving processes are run
    """
    # the following line has been disabled - the running on empty inputs is the serving manager
    # decision - please do not remove below line for documentation purposes
    # dct_servers_inputs_filtered = {k:v for k,v in dct_servers_inputs.items() if len(v) > 0} 
    dct_servers_inputs_filtered = dct_servers_inputs

    dct_servers_outputs = self._serving_manager.predict_parallel(
      dct_servers_inputs_filtered,
      inprocess=self.in_process_serving, # default is paralel!
    )
    self.set_loop_stage('6.1.serve.run.add_data_info')
    self._app_monitor.add_data_info(val=len(dct_servers_outputs), stage=ct.NR_INFERENCES)
    return dct_servers_outputs

  def append_servers_outputs_for_business_plugins(self, dct_servers_outputs):
    """
    Main loop step:
      Append inferences (servers outputs) to the corresponding plugins
    """
    self._data_handler.append_inferences(dct_servers_outputs)
    dct_business_inputs = self._data_handler.dct_business_inputs
    return dct_business_inputs

  def run_business_manager(self, dct_business_inputs):
    """
    Main loop step:
      Plugins are executed
    """
    self._business_manager.execute_all_plugins(dct_business_inputs)
    return
  

  def communicate_recv_and_handle(self):
    """
    Main loop step:
      Receives commands from the server and executes them by using the 
      ExecutionEngineCommandHandlers "mixin" class where all the handlers are defined
      using the simple DecentrAIObject mechanism
    """
    received_commands = self._comm_manager.maybe_process_incoming()
    return_code, status = None, None
    for command_type, (command_content, sender_addr, initiator_id, session_id) in received_commands:
      with self.log.managed_lock_resource(ct.LOCK_CMD):
        try:
          if isinstance(command_content, dict):
            sender_addr = command_content.get(ct.COMMS.COMM_RECV_MESSAGE.K_SENDER_ADDR, None)
            initiator_id = command_content.get(ct.PAYLOAD_DATA.INITIATOR_ID)
            session_id = command_content.get(ct.PAYLOAD_DATA.SESSION_ID)
          #endif
          self.P("'{}' cmd from <{}:{}>".format(        
            command_type, initiator_id, sender_addr), color='y', boxed=True,
          )
          if True:
            self.P("  Command content: {}".format(str(command_content)[:250]), color='y')
          res = self.run_cmd(
            # command string
            cmd=command_type, 
            # **kwargs
            command_content=command_content, 
            initiator_id=initiator_id,
            session_id=session_id,
          )
          if res is not None:
            self.P("  Command '{}' returned: {}".format(command_type, res), color='y')
            return_code, status = res
        except:
          msg = "CRITICAL error in `communicate_recv_and_handle` for command: '{}' originating from {}:{}\nContent: {}".format(
            command_type, initiator_id, session_id, command_content)
          self.P(msg, color='r')
          self._create_notification(
            notif=ct.STATUS_TYPE.STATUS_EXCEPTION, msg=msg, autocomplete_info=True,
            initiator_id=initiator_id, session_id=session_id,
          )
        #end try-except
      # endwith lock
    #endfor

    return return_code, status

  def communicate_send(self, payloads, commands, status=None):
    """
    Main loop step:
      Sends all the messages and payloads collected in this main loop iteration;      
    """    
    for cmd in commands:
      self._comm_manager.send(data=cmd, event_type='COMMAND')

    nr_payloads = 0
    for payload in payloads:
      # cleans the payloads in current thread and executes parallel heavy ops that do not modify the payload inplace
      self._heavy_ops_manager.run_all_comm_async(payload)
      if len(payload) > 0:
        nr_payloads += 1
        self._comm_manager.send(data=payload, event_type='PAYLOAD')

    self._app_monitor.add_data_info(val=nr_payloads, stage=ct.NR_PAYLOADS)

    for notif in self._handle_all_notifications():
      self._comm_manager.send(data=notif, event_type='NOTIFICATION')


    self._maybe_send_heartbeat(
      status=status,
      full_info=self.cfg_heartbeat_timers,
      send_log=self.cfg_heartbeat_log,
      )

    return
  

    

  def maybe_show_timers(self):
    threshold_no_show = 0.0001
    
    self.__loop_stage = "10.1.1"
    
    if False and not self._recorded_first_object_tree: # DISABLED for the moment
      sleep(5)
      self._recorded_first_object_tree = True
      self._save_object_tree(
        fn='obj_tree_startup.txt',
        save_top_only=True,
        top=100,
      )
        
    self.__loop_stage = "10.1.2"
        
    if (time() - self._last_timers_dump) > self.cfg_timers_dump_interval:
      self.P("Timer dump interval of {}s reached.".format(self.cfg_timers_dump_interval))
      self._last_timers_dump = time()
      self.log.show_timers(
        threshold_no_show=threshold_no_show, 
        color=ct.COLORS.TIMERS, 
        selected_sections=['main'],
        indent=4,
        obsolete_section_time=15 * 60 # 15 min obsolete sections
      )
      
      if self.cfg_extended_timers_dump:        
        self.__loop_stage = "10.1.3"
        self._app_monitor.log_sys_mon_info(color=ct.COLORS.STATUS)        
        self.__loop_stage = "10.1.4"
        # This main-loop stage follows result collection. Other summary callers
        # can run mid-request and retain the default non-quiescent context.
        self._serving_manager.get_active_servers(show=True, color='d', shm_context='after_collection')
  
      self.__loop_stage = "10.1.5"
      if False:
        # just for debug purposes -> set to True in order to save timers (together with the timers graph)
        # then investigate them a separate process by instantiating a Logger object and then setting
        # log.timers = data['timers']; log.timer_level = data['timer_level'] etc
        self.log.save_pickle_to_output(
          data={
            'timers' : self.log.timers,
            'timer_level' : self.log.timer_level,
            'opened_timers' : self.log.opened_timers,
            'timers_graph' : self.log.timers_graph,
            '_timer_error' : self.log._timer_error
          },
          fn='{}_timers.pickle'.format(self.log.file_prefix)
        )
      #endif
    #endif
    self.__loop_stage = "10.1.5.1"
    
    if self._reset_timers:
      self.log.show_timers(threshold_no_show=threshold_no_show, obsolete_section_time=3*60) 
      self.log.reset_timers()
      self.log.start_timer(ct.TIMER_APP)
      self._reset_timers = False
    #endif
    
    self.__loop_stage = "10.1.6"
    return

  def comm_manager_show_info(self):
    self._comm_manager.maybe_show_info()    
    return

  def _maybe_log_offline_status(self):
    if not self.cfg_work_offline or self._comm_manager is None or not self._comm_manager._has_failed_comms():
      return
    now = time()
    if (now - self._last_offline_log) < ct.COMMS.COMM_SECS_SHOW_INFO:
      return
    self._last_offline_log = now

    comm_attempts = [
      "{}:try={} fails={}".format(
        name,
        getattr(comm, "_nr_conn_retry_iters", None),
        getattr(comm, "_total_conn_fails", None),
      )
      for name, comm in self._comm_manager._dct_comm_plugins.items()
      if comm is not None
    ]
    attempts_str = "; ".join(comm_attempts) if len(comm_attempts) > 0 else "no comm plugins"
    self.P(f"WORK_OFFLINE enabled; reconnect attempts: {attempts_str}", color='r')
    return

  def _exception_state_metadata(self, value, depth=0):
    """Describe runtime data without persisting payload or inference content.

    Parameters
    ----------
    value : object
      Runtime input, output or payload container.
    depth : int, optional
      Current bounded traversal depth.

    Returns
    -------
    dict
      Type, cardinality and array-shape metadata without scalar values or
      dictionary keys.
    """
    summary = {'type': type(value).__name__[:64]}
    if isinstance(value, np.ndarray):
      summary['shape'] = tuple(int(size) for size in value.shape[:8])
      summary['dtype'] = str(value.dtype)[:32]
      return summary
    if type(value) in (str, bytes, bytearray):
      summary['length'] = len(value)
      return summary
    if depth >= 3:
      return summary
    if type(value) is dict:
      count = len(value)
      items = []
      for index, item in enumerate(value.items()):
        if index >= 16:
          break
        items.append(item)
      summary['count'] = count
      summary['truncated'] = count > 16
      summary['items'] = [
        {
          'key_type': type(key).__name__[:64],
          'value': self._exception_state_metadata(item, depth + 1),
        }
        for key, item in items[:16]
      ]
    elif type(value) in (list, tuple, deque):
      count = len(value)
      items = []
      for index, item in enumerate(value):
        if index >= 16:
          break
        items.append(item)
      summary['count'] = count
      summary['truncated'] = count > 16
      summary['items'] = [
        self._exception_state_metadata(item, depth + 1)
        for item in items[:16]
      ]
    elif type(value) in (set, frozenset):
      summary['count'] = len(value)
    return summary

  def _main_loop_exception_summary(self, exc):
    """Build content-free exception evidence for logs and crash artifacts.

    Parameters
    ----------
    exc : BaseException
      Main-loop failure. Its message and traceback source lines are omitted.

    Returns
    -------
    dict
      Bounded exception class, loop stage and frame locations.
    """
    safe = lambda value, limit: re.sub(r'[^A-Za-z0-9_.-]', '_', str(value))[:limit]
    frames = traceback.extract_tb(exc.__traceback__, limit=16)
    return {
      'type': safe(type(exc).__name__, 96),
      'stage': safe(getattr(self, '_Orchestrator__loop_stage', 'unknown'), 128),
      'frames': [
        {
          'file': safe(os.path.basename(frame.filename), 128),
          'line': int(frame.lineno),
          'function': safe(frame.name, 128),
        }
        for frame in frames
      ],
    }

  def _private_serving_redaction_active(self):
    """Fail closed when actual serving-profile privacy cannot be established.

    Returns
    -------
    bool
      Whether object graph diagnostics must remain disabled.
    """
    manager = getattr(self, '_serving_manager', None)
    if manager is None:
      return False
    try:
      return manager.private_content_redaction_active()
    except Exception:
      return True

  def _save_exception_main_loop_state(self, txt, exception_summary=None, **save_kwargs):
    """Persist bounded failure evidence without runtime content values.

    Pipeline configuration is already canonical and redacted. Per-lap capture,
    serving, business and outbound payload objects are replaced by structural
    metadata before serialization.
    """
    private_runtime_fields = (
      'captures_data_metadata', 'dct_servers_inputs', 'dct_servers_outputs',
      'dct_business_inputs', 'payloads',
    )
    # ``txt`` remains in the call contract for compatibility, but may contain
    # request data through an exception message and is never persisted.
    save_kwargs = dict(save_kwargs)
    for field in private_runtime_fields:
      if field in save_kwargs:
        save_kwargs[field] = self._exception_state_metadata(save_kwargs[field])
    if not isinstance(exception_summary, dict):
      exception_summary = {'type': 'Exception', 'stage': 'unknown', 'frames': []}
    safe_exception = {
      'type': re.sub(r'[^A-Za-z0-9_.-]', '_', str(exception_summary.get('type', 'Exception')))[:96],
      'stage': re.sub(r'[^A-Za-z0-9_.-]', '_', str(exception_summary.get('stage', 'unknown')))[:128],
      'frames': [],
    }
    for frame in exception_summary.get('frames', [])[:16]:
      if not isinstance(frame, dict):
        continue
      safe_exception['frames'].append({
        'file': re.sub(r'[^A-Za-z0-9_.-]', '_', str(frame.get('file', 'unknown')))[:128],
        'line': int(frame.get('line', 0)) if isinstance(frame.get('line', 0), int) else 0,
        'function': re.sub(r'[^A-Za-z0-9_.-]', '_', str(frame.get('function', 'unknown')))[:128],
      })
    save_kwargs['exception'] = safe_exception
    fn = '{}_main_loop_exception'.format(self.log.now_str())
    self.log.save_pickle_to_output(data=save_kwargs, fn=fn + '.pickle', subfolder_path='main_loop_exceptions')
    with open(os.path.join(self.log.get_output_folder(), fn + '.txt'), 'w') as fhandle:
      fhandle.write(json.dumps(safe_exception, sort_keys=True))
    return

  def asynchronous_communication(self):
    while not self.__done:
      start_it = time()
      self.log.start_timer('main_loop', section='asynchronous_communication')
      try:
        
        self._maybe_send_heartbeat(      
          status=None,
          full_info=self.cfg_heartbeat_timers,
          send_log=self.cfg_heartbeat_log,
        )
        
        lst_payloads, lst_commands = [], []

        # Commands section
        nr_commands = 0
        for instance_hash, deq in self._business_manager.comm_shared_memory['commands'].items():
          while len(deq) > 0:
            lst_commands += deq.popleft()
            nr_commands += 1
        #endfor
        
        self.communicate_send(
          payloads=[],
          commands=lst_commands,
          status=None,
        ) 
                
        if nr_commands > 0:
          sleep(0.02)  
     
        return_code, status = self.communicate_recv_and_handle()
              
        # Payload section
              
        while len(self._non_business_payloads) > 0:
          lst_payloads.append(self._non_business_payloads.popleft())
              
        for instance_hash, deq in self._business_manager.comm_shared_memory['payloads'].items():
          while len(deq) > 0:
            lst_payloads.append(deq.popleft())
        #endfor
        
        self.communicate_send(
          payloads=lst_payloads,
          commands=[],
          status=status
        ) 

        if return_code is not None:
          self._return_code = return_code
          self.P("Setting and executing return code {}".format(self._return_code), color='r')
      except Exception as e:
        self.P("CRITICAL ERROR {} in asynchoronous communication:\n{}\n{}".format(
          e, traceback.format_exc(), self.log.get_error_info(return_err_val=True))
        )
      self.log.end_timer('main_loop', section='asynchronous_communication')
      it_time = time() - start_it
      self._last_async_comm_sleep = max(1 / (2*self.cfg_main_loop_resolution) - it_time, 0.00001)
      sleep(self._last_async_comm_sleep)
    #endwhile
    return


  def _init_main_loop(self):
    self.P('Starting device main loop...', color='g')
    self._maybe_send_heartbeat(
      status=None,
      full_info=True,
      send_log=False,
    )
    self._bootstrap_admin_pipeline_startup()
    self.maybe_start_serving_processes(warmup=True)
    return

  def _bootstrap_admin_pipeline_startup(self):
    """
    Prime the async admin lane before serving warmup runs.

    Returns
    -------
    None
        Starts admin capture/plugin state and queues one initial admin delivery
        when async admin dispatch is enabled and `admin_pipeline` is present.

    Notes
    -----
    This keeps the global startup ordering intact for the normal node path, but
    ensures `admin_pipeline` instances, capture threads, and one initial admin
    delivery are ready as early as possible on cold boot.
    """
    if not self.cfg_admin_pipeline_async_dispatch:
      return

    self.P("Admin bootstrap entry: selecting running streams before serving warmup.", color='b')
    self.choose_current_running_streams()
    current_stream_keys = sorted(list((self._current_dct_config_streams or {}).keys()))
    self.P(
      "Admin bootstrap current running streams after selection: {}.".format(current_stream_keys),
      color='b',
    )
    admin_running_streams = self._get_admin_pipeline_running_streams_snapshot()
    self.P(
      "Admin bootstrap admin-only running streams snapshot: {}.".format(
        sorted(list(admin_running_streams.keys()))
      ),
      color='b',
    )
    if len(admin_running_streams) == 0:
      self.P("Admin bootstrap skipped: admin_pipeline is not present in running streams.", color='y')
      return

    admin_stream_config = admin_running_streams[ct.CONST_ADMIN_PIPELINE_NAME]
    admin_runtime_streams = self._get_admin_pipeline_runtime_streams_snapshot()
    if len(admin_runtime_streams) == 0:
      self.P(
        "Admin bootstrap skipped: runtime configuration is not available.",
        color='y',
      )
      return
    self.P(
      "Admin bootstrap: priming '{}' capture and admin instances before serving warmup.".format(
        ct.CONST_ADMIN_PIPELINE_NAME
      ),
      color='b',
    )
    with self.__capture_manager_lock:
      self.P(
        "Admin bootstrap: calling ensure_stream_capture('{}').".format(
          ct.CONST_ADMIN_PIPELINE_NAME
        ),
        color='b',
      )
      capture_ready = self._capture_manager.ensure_stream_capture(admin_stream_config)
    self.P(
      "Admin bootstrap capture state for '{}': ready={}.".format(
        ct.CONST_ADMIN_PIPELINE_NAME,
        capture_ready,
      ),
      color='b',
    )

    self._business_manager.bootstrap_admin_pipeline_instances(admin_runtime_streams)
    self._collect_admin_pipeline_inputs_once(running_streams=admin_running_streams)
    self.P("Admin bootstrap completed before serving warmup.", color='b')
    return


  @property
  def _main_loop_timer_name(self):
    return ct.TIMER_MAIN_LOOP + '_{}'.format(self.cfg_main_loop_resolution)


  def forced_shutdown(self, code=ct.CODE_EXCEPTION):
    if self._app_monitor is not None: 
      self._app_monitor.shutdown()

    self.__done = True
    self._maybe_exception_stop()
    self.close_main_loop()
    return code

  def maybe_simulate_mlstop(self):
    main_loop_iters = self._main_loop_counts['ITER']
    if main_loop_iters < self.debug_simulated_mlstop_start:
      return
    if self.debug_simulated_mlstop > 0 and self.__simulated_mlstops < self.debug_simulated_mlstop_count:
      self.P(f"Simulated MLSTOP after {main_loop_iters} iterations({self.__simulated_mlstops + 1}/{self.debug_simulated_mlstop_count}).", color='r')
      sleep(self.debug_simulated_mlstop)
      self.__simulated_mlstops += 1
    return
  
  
  def check_shutdown_reset_by_file(self) -> bool:
    if os.path.exists(SHUTDOWN_RESET_FILE):
      os.unlink(SHUTDOWN_RESET_FILE)
      result = True
    else:
      result = False
    return result
  
  def shutdown_reset_erase(self):
    import shutil
    FOLDERS = [
      'network_monitor/'
    ]
    FILES = [
    ]
    # delete all FOLDERS folders and all files in FILES
    for folder in FOLDERS:
      full_path = self.log.get_data_subfolder(folder)
      self.P("Deleting folder '{}'".format(full_path), color='r')
      shutil.rmtree(full_path, ignore_errors=True)
    #endfor
    for file in FILES:
      fn = self.log.get_data_file(file)
      self.P("Deleting file '{}'".format(fn), color='r')
      os.unlink(fn)
    #endfor
    return


  def apply_cached_node_oracles_to_whitelist(self):
    if self.blockchain_manager is None:
      # If not blockchain_manager exists that may be
      # due to VPN fleet so we don't log to avoid spamming
      return 0
    if self.blockchain_manager.evm_network == "VPN":
      # In VPN fleet there is no blockchain manager and no oracles to refresh, so we just return
      # without logging to avoid spamming the logs with failed refresh attempts.
      return 0
    with self.__node_oracle_refresh_lock:
      oracles = list(self.__cached_node_oracles)
      version = self.__node_oracle_refresh_version
      registered = self.__cached_summary_registry if self._use_summary_oracle_refresh else ()
    if not oracles or version == self.__node_oracle_apply_version:
      return 0
    try:
      if self._use_summary_oracle_refresh:
        # The main loop can resume well after the refresh thread populated its cache.
        # Recheck only the registered identities, without a second RPC or trust in an expired report.
        still_fresh = set(self.netmon.resolve_summary_oracles(registered))
        oracles = [pair for pair in oracles if pair[0] in still_fresh]
        if len(oracles) < max(1, len(registered) // 2):
          with self.__node_oracle_refresh_lock:
            if version == self.__node_oracle_refresh_version:
              self.__node_oracle_apply_version = version  # Only retire the snapshot we actually checked.
          return 0
      existing = set(self.whitelist_full)
      missing_oracles = []
      for oracle_data in oracles:
        if isinstance(oracle_data, (list, tuple)):
          oracle_addr = oracle_data[0] if len(oracle_data) > 0 else None
          oracle_alias = oracle_data[1] if len(oracle_data) > 1 else ""
        else:
          oracle_addr = oracle_data
          oracle_alias = ""
        if not oracle_addr:
          continue
        prefixed_addr = self.blockchain_manager.maybe_add_prefix(oracle_addr)
        if prefixed_addr in existing:
          continue
        existing.add(prefixed_addr)
        oracle_entry = oracle_addr if not oracle_alias else "{} {}".format(oracle_addr, oracle_alias)
        missing_oracles.append(oracle_entry)
      #endfor

      # Commit to the local allowlist only while this registry snapshot is still current.
      # Registry RPC and summary identity resolution both happen outside this short critical section.
      with self.__node_oracle_refresh_lock:
        if version != self.__node_oracle_refresh_version or version == self.__node_oracle_apply_version:
          return 0
        if missing_oracles:
          self.blockchain_manager.add_address_to_allowed(missing_oracles)
        self.__node_oracle_apply_version = version
      if not missing_oracles:
        self.P("All blockchain oracle nodes are already whitelisted.", color='g')
        return 0

      self.P("Added {} missing blockchain oracle node(s) to whitelist.".format(len(missing_oracles)), color='g')
      return len(missing_oracles)
    except Exception as exc:
      self.P("Failed to apply cached node oracles to whitelist: {}\n{}".format(exc, traceback.format_exc()), color='r')
      return 0


  def refresh_node_oracles_cache(self):
    if self.blockchain_manager is None:
      # If not blockchain_manager exists that may be
      # due to VPN fleet so we don't log to avoid spamming
      return 0
    # In VPN fleet there is no blockchain manager and no oracles to refresh, so we just return
    # without logging to avoid spamming the logs with failed refresh attempts.
    if self.blockchain_manager.evm_network == "VPN":
      return 0
    try:
      if self._use_summary_oracle_refresh:
        # Retire a previous pending snapshot before a new attempt, including a failed registry read.
        with self.__node_oracle_refresh_lock:
          self.__cached_node_oracles = []
          self.__cached_summary_registry = ()
          self.__node_oracle_refresh_version += 1  # Invalidate applications already holding a copy.
          refresh_attempt = self.__node_oracle_refresh_version
        try:
          # Use the protocol registry once per cycle and count distinct identities.
          registered = list(dict.fromkeys(address.lower() for address in self.bc.get_eth_oracles()))
        except Exception as exc:
          self.P("Oracle registry read failed during summary refresh: {}".format(exc), color='y')
          return 0
        if not registered:
          self.P("Oracle registry returned no members during summary refresh.", color='y')
          return 0
        oracles = self.netmon.resolve_summary_oracles(registered)
        if len(oracles) < max(1, len(registered) // 2):
          self.P("Fresh summaries resolve {} of {} registered oracles; keeping the current allowlist.".format(
            len(oracles), len(registered)), color='y')
          return 0
        aliases = []
      else:
        oracles, aliases = self.bc.get_oracles(wait_interval=0)
      if len(oracles) == 0:
        self.P("No blockchain oracle nodes found. Nothing new to cache.", color='y')
        return 0
      cached_oracles = []
      for idx, oracle_addr in enumerate(oracles):
        oracle_alias = aliases[idx] if idx < len(aliases) else ""
        cached_oracles.append((oracle_addr, oracle_alias))
      with self.__node_oracle_refresh_lock:
        if self._use_summary_oracle_refresh:
          if refresh_attempt != self.__node_oracle_refresh_version:
            return 0  # A newer attempt already retired this result while its registry read was in flight.
          self.__cached_summary_registry = tuple(registered)
        self.__cached_node_oracles = cached_oracles
        self.__node_oracle_refresh_version += 1
      return len(oracles)
    except Exception as exc:
      self.P("Failed to refresh node oracles: {}\n{}".format(exc, traceback.format_exc()), color='r')
      return 0


  def node_oracle_refresh_loop(self):
    while not self.__done:
      now = time()
      if now - self._last_oracle_update >= CHECK_NODE_ORACLES_EVERY:
        # The timestamp is updated before the refresh attempt, so failed refreshes
        # are retried only after the next configured interval.
        self._last_oracle_update = now
        self.refresh_node_oracles_cache()
      sleep(NODE_ORACLE_REFRESH_THREAD_SLEEP)
    return


  def main_loop(self):
    """
    This is the main loop that orchestrates all the processes, managers and their worker threads.
    
    If the loop is stopped/locked at a particular `__loop_stage` check the first time it occured and
    go back on log to see where that particular stage progress stopped. Multiple layers of loop stage
    debug info have been added for debug purposes.

    A stop requested during start-up (``request_stop``, called by the SIGTERM handler) is acted on before
    the first lap: when ``_return_code`` is set once ``_init_all_processes`` returns, ``_init_main_loop``
    and the loop are skipped; when it is set during ``_init_main_loop``, the loop is skipped. In both cases
    the ``finally`` still runs ``close_main_loop``.

    Returns
    -------
    int or None
      The return code: one set earlier (by a command or by ``request_stop``), ``ct.CODE_SHUTDOWN`` or
      ``ct.CODE_EXCEPTION`` from the end-of-lap checks, ``ct.CODE_EXCEPTION`` after an exception, or None
      when the loop ended without a return code (for example after a flag-file shutdown-reset).

    Examples
    --------
    >>> return_code = eng.main_loop()   # entrypoint.main()
    """
    captures_data_metadata, dct_servers_inputs, dct_servers_outputs, dct_business_inputs, payloads = None, None, None, None, None
    check_ram_on_shutdown = self.check_ram_on_shutdown
    shutdown_reset_required = False
    try:
      return_code = None
      
      # Complete dAuth and start the managers. A stop requested meanwhile (request_stop, called by the SIGTERM
      # handler) means no new dAuth round starts, and it is acted on right below.
      self._init_all_processes()      
      if self._return_code is None:
        # No stop was requested while dAuth or the managers were starting: send the first heartbeat, prime
        # the admin pipeline and warm up serving. With a stop requested all three are skipped.
        self._init_main_loop()
      # Read the stop request once more, after the warm-up, so the loop below is skipped when it is set.
      return_code = self._return_code
      if return_code is not None:
        self.P("Stop requested during start-up (return code {}): closing without entering the main loop.".format(
          return_code), color='r')
      
      # Enter the loop only without a stop request; otherwise the finally below closes the node at once, and
      # no first lap starts the business plugins only for them to be closed again.
      while return_code is None and not self.__done:
        
        shutdown_reset_required = self.check_shutdown_reset_by_file()
        if shutdown_reset_required:
          self.__done = True
          self.P("SHUTDOWN-RESET REQUEST BY FLAG-FILE", color='r', boxed=True)
          continue
        
        self.__loop_stage = "0"
        self.log.start_timer(self._main_loop_timer_name)
        self.__loop_stage = "0.maybe_delay"
        self._maybe_delay_main_loop()
        self.__loop_stage = "0.save_info"
        self._maybe_save_local_info()
        self._ensure_admin_pipeline_collection_health()
        self._main_loop_counts['ITER'] += 1
        
        #1. Choose only the streams that should be run this step - copy from ConfigManager
        self.__loop_stage = "1.sel.run.pipe"
        self.choose_current_running_streams()

        # 1.1. Simulate MLSTOP
        self.__loop_stage = "1.1.sim.mlstop"
        self.maybe_simulate_mlstop()

        #2. Call the BusinessManager to start new business plugins and kill the unused ones
        self.__loop_stage = '2.bm.refresh.main'
        in_use_ai_engines = self.refresh_business_plugins()

        #3. Start the serving process. WARNING: potentially blocking if inprocess == True
        self.__loop_stage = '3.serving.start'
        self.maybe_start_serving_processes(in_use_ai_engines=in_use_ai_engines)

        #4. Collect data from all streams
        self.__loop_stage = '4.collect'
        dct_captures = self.collect_data()

        #5. Update the main loop data handler
        self.__loop_stage = '5.handle'
        self.update_main_loop_data_handler(dct_captures=dct_captures)

        #6. Inference step - all collected data are aggregated for inference and needed serving processes are run
        self.__loop_stage = '6.serve.data'
        dct_servers_inputs = self.aggregate_collected_data_for_serving_manager()
        
        #   WARNING: potentially blocking if inprocess == True
        self.__loop_stage = '6.1.serve.run'
        dct_servers_outputs = self.run_serving_manager(dct_servers_inputs=dct_servers_inputs)

        #7. Business plugins inputs preparation step
        #   - Append captures to the corresponding business plugins
        #   - Append inferences (servers outputs) to the corresponding business plugins
        self.__loop_stage = '7.bp.prep'
        self.append_captures_for_business_plugins() ### the business inputs at this point are stored internally in DataAggregationManager
                
        self.__loop_stage = '7.1.bp.serve'
        dct_business_inputs = self.append_servers_outputs_for_business_plugins(dct_servers_outputs=dct_servers_outputs)

        #8. Business Plugins are executed
        self.__loop_stage = '8.bp.run'
        self.run_business_manager(dct_business_inputs=dct_business_inputs)

        #9. Apply any refreshed blockchain oracle nodes to local whitelist
        self.__loop_stage = '9.node.oracles'
        self.apply_cached_node_oracles_to_whitelist()

        #10. Comm info, timers, ... - later we gonna check for total comm failures
        self.__loop_stage = '10.logs'
        self.comm_manager_show_info()
        self._maybe_log_offline_status()


        self.log.stop_timer(self._main_loop_timer_name)
        
        self.__loop_stage = '10.1.log.tm'
        self.maybe_show_timers() # show timers after main timer is closed
        # now we signal we should send the startup log
        
        self.__loop_stage = '10.2.sendlog'
        self._maybe_send_startup_log()
        self.__is_mlstop_dangerous = True # first iter surely done

        return_code = self._return_code

        self.__loop_stage = '11.checks'
        if (not self.cfg_work_offline) and self.comm_manager.has_failed_comms:
          self.P("Shutdown initiated due to multiple failure in communication!", color='r')
          return_code = ct.CODE_EXCEPTION

        if self.check_shutdown_on_missing_streams():
          self.P("Shutdown initiated due NO streams and SHUTDOWN_NO_STREAMS==True!", color='r')
          return_code = ct.CODE_SHUTDOWN
          
        if self._app_monitor.critical_alert:          
          msg = "************** Restart in {}s initiated due to LOW MEMORY! **************".format(SHUTDOWN_DELAY)
          self.P('**************************************************************************', color='r')
          self.P(msg, color='r')
          self.P('**************************************************************************', color='r')
          self._create_notification(
            notif=ct.STATUS_TYPE.STATUS_EXCEPTION,
            msg=msg,
            displayed=True,
          )
          self.__is_mlstop_dangerous = False 
          sleep(SHUTDOWN_DELAY) # allow notification to be send!
          return_code = ct.CODE_EXCEPTION
          check_ram_on_shutdown = False
        #endif critical alert
        
        if return_code is not None:
          self.__loop_stage = '12.break'
          self.P("WARNING: Exiting MLOOP({}).".format(return_code), color='r')
          self.__is_mlstop_dangerous = False 
          break
      #enwhile
      # post loop exit save object tree
      if check_ram_on_shutdown:
        self._save_object_tree(
          fn='obj_mem_shutdown.txt',
          save_top_only=False,
          top=100,
        )
    except BaseException as exc:
      return_code = ct.CODE_EXCEPTION
      exception_summary = self._main_loop_exception_summary(exc)
      self.P('Exception in main loop: {}'.format(
        json.dumps(exception_summary, sort_keys=True)), color='r')
      if check_ram_on_shutdown:
        self._save_object_tree(
          fn='obj_mem_mainloop_exception.txt',
          save_top_only=False,
          top=100,
        )      
      self._maybe_exception_stop()
      self._save_exception_main_loop_state(
        '',
        exception_summary=exception_summary,
        captures_data_metadata=captures_data_metadata,
        dct_servers_inputs=dct_servers_inputs,
        dct_servers_outputs=dct_servers_outputs,
        dct_business_inputs=dct_business_inputs,
        payloads=payloads,
        dct_config_streams=self._config_manager.dct_config_streams if self._config_manager is not None else None,
      )      
    finally:
      self.close_main_loop()
    #end try-except-finally

    try:
      self.P('Returning from main loop with return code: {}'.format(return_code), color='r')
      self.log.stop_timer(ct.TIMER_APP, skip_first_timing=False)
      self.log.show_timers()
      self._app_monitor.shutdown()
    except Exception as e:
      self.P('Exception in finalization of main loop: {}'.format(e), color='r')
    
    if shutdown_reset_required:
      self.P("Initiating SHUTDOWN-RESET data erase", color='r')
      self.shutdown_reset_erase()

    return return_code
  
    
