"""
This plugin handles the following base functionality:
 - checks for new versions on the git server and restarts the EE if a new version is available
 - sends the config_startup.json file to the git server on request
 - receives the config_startup.json file from the git server on request
 - restarts the EE if the running time is above a certain threshold (default 2.5 days)
 
 
 
Examples:

{
  "EE_ID": "aid_hpc",
  "SB_ID": "aid_hpc",
  "ACTION": "UPDATE_PIPELINE_INSTANCE",
  "PAYLOAD": {
    "NAME": "admin_pipeline",
    "SIGNATURE": "UPDATE_MONITOR_01",
    "INSTANCE_ID": "UPDATE_MONITOR_01_INST",
    "INSTANCE_CONFIG": {
      "INSTANCE_COMMAND": {
        "COMMAND": "GET_CONFIG"
      }
    }
  },
  "INITIATOR_ID": "Explorer_xxxx",
  "EE_SIGN": "MEQCIEN1AH1NJ5A60L9xeKAa_EBliFDiBuR5-dWsqtjI6hz4AiB-zBSnyxQGRqmTud6QHGjquTDEcEQd2h4f2i1ZaKPzRQ==",   
  "EE_SENDER": "0xai_A6IrUO8pNoZrezX7UhYSjD7mAhpqt-p8wTVNHfuTzg-G",
  "EE_HASH": "47a9913c1f0b1cb5a4b29147cdcd9fd34c4235c9476c66521bbbd4ca1c84b69e"
}


{
  "EE_ID": "aid_hpc",
  "SB_ID": "aid_hpc",
  "ACTION": "UPDATE_PIPELINE_INSTANCE",
  "PAYLOAD": {
    "NAME": "admin_pipeline",
    "SIGNATURE": "UPDATE_MONITOR_01",
    "INSTANCE_ID": "UPDATE_MONITOR_01_INST",
    "INSTANCE_CONFIG": {
      "INSTANCE_COMMAND": {
        "COMMAND": "SAVE_CONFIG",
        "DATA": "eNqNVttu4zYQfa6/QlX7mPiSIrttgKJlJNrmRiJViUrWLQJCrp6elpuMqz7V32tVJQMTr7uP32WI7TeHz/27/R+Ug/VUS03Yp1WYiijNZxuh6WX8s/VsnvE7MOqAR1O3j9D+cb42E="   
      }
    }
  },
  "INITIATOR_ID": "Explorer_xxxx",
  "EE_SIGN": "MEUCIQC2B_WWthwdK2sXSCtuFJ0_YmevvDDpUaNLfDn2SF2PGgIgURac5MspmGFyJxccGOYOAVghb_gX-ogR7StG3y-9u-c=",   
  "EE_SENDER": "0xai_A6IrUO8pNoZrezX7UhYSjD7mAhpqt-p8wTVNHfuTzg-G",
  "EE_HASH": "38b557b6b673f75d7a809d637bf93420d477fdddc109a90b86c2fc7a3a57a7aa"
} 
 
"""
from naeural_core.business.base import BasePluginExecutor
from naeural_core import constants as ct
from naeural_core.config.runtime_dauth_credentials import GIT_TOKEN_REF, get_dauth_credentials
from naeural_core.utils.process_credentials import REDACTED, redact_command
import os


def _update_token(monitor):
  """Resolve the configured version-check credential at the HTTP boundary.

  Parameters
  ----------
  monitor : UpdateMonitor01Plugin
    Updater with a configured token or the stock dAuth reference.

  Returns
  -------
  str or None
    Credential for this version request.

  Examples
  --------
  >>> _update_token(monitor)  # doctest: +SKIP
  """
  token = monitor.cfg_version_token
  if token != GIT_TOKEN_REF:
    return token  # Preserve explicit custom and public update settings.
  credentials = get_dauth_credentials(getattr(monitor, 'global_shmem', None))
  if credentials is None:
    return os.getenv("EE_GITVER")  # Keep the standalone/legacy resolver available.
  if (getattr(monitor, '_stream_id', None) == ct.CONST_ADMIN_PIPELINE_NAME
      and getattr(monitor, 'cfg_instance_id', None) == "UPDATE_MONITOR_01_INST"):
    return credentials.get("EE_GITVER")  # The private grant is specific to the node's update monitor.
  return None


class UpdateCt:
  VERSION_RESTART = "VERSION UPDATE RESTART"
  FORCED_RESTART = "FORCED RESTART"

__VER__ = '0.1.0.0'

_CONFIG = {
  **BasePluginExecutor.CONFIG,

  # default working hours should be non-stop
  'WORKING_HOURS': [], 
  # "WORKING_HOURS"       : [["08:30", "09:30"]],    
  
  "PROCESS_DELAY"       : 5 * 60,  # seconds between process calls
  "DELAYED_VERSION_CHECK" : 10 * 60,  # the version checks will be postponed for this ammount of seconds after restart
  
  "FORCE_RESTART_AFTER" : 3600 * 24 * 2,  # days restart time
  "REBOOT_ON_RESTART"   : False,

  "DELAY_RESTART_ON_ORACLE": False,
  "CONSENSUS_WINDOW": 30 * 60,  # seconds during which the restart will be delayed
  # if too close to epoch end(before or after)
  
  "BUILD_DELAY"         : 10 * 60,

  'ALLOW_EMPTY_INPUTS'  : True,
  
  'SERVER_URL'          : '',


  "VERSION_TOKEN"       : None,
  "VERSION_URL"         : None,
  
  "LOG_INFO"            : False,

  "RESTART_ON_BEHIND"   : True,

  "USE_YAML"            : False,
  "RELEASE_TAG"         : "staging",

  # debug stuff
  # end debug stuff

  'VALIDATION_RULES': {
    **BasePluginExecutor.CONFIG['VALIDATION_RULES'],
  },
}

class UpdateMonitor01Plugin(BasePluginExecutor):
  CONFIG = _CONFIG

  def __init__(self, **kwargs):
    super(UpdateMonitor01Plugin, self).__init__(**kwargs)
    return


  def on_init(self):
    self.__update_monitor_startup_time = self.time()
    self._update_monitor_count = 0
    self.__logo = False
    self.__failed_download = False
    self.__restart_inititated = False
    self.__restart_inititated_time = None
    self.__restart_offset = None
    DEFAULT_STATE = {
      "last_update" : None,
      "last_prev"   : None,
      "last_new"    : None,
    }
    self.__state = self.cacheapi_load_json(default=DEFAULT_STATE)
    self.P("Update Monitor initialized:\nState: {}\nWorking hours: {}".format(
      self.__state, self.cfg_working_hours
    ))

    self.__maybe_config_supervisor_restart_offset()

    return

  def is_near_epoch_end(self, return_time_left):
    """
    Check if we are near the epoch end(right before or right after)
    Parameters
    ----------
    return_time_left : bool
        If True, returns the time left until consensus window passes(or 0 if not in window)

    Returns
    -------
    res : is_near_end or (is_near_end, time_left), where
        is_near_end : bool
            True if we are near the epoch end
        time_left : float
            Time left until consensus window passes (0 if not in window)
    """
    """Check if we are near the epoch end(right before or right after)"""
    curr_epoch_start_ts = self.netmon.epoch_manager.get_current_epoch_start().timestamp()
    curr_epoch_end_ts = self.netmon.epoch_manager.get_current_epoch_end().timestamp()
    check_interval = self.cfg_consensus_window / 2  # seconds
    now_ts = self.time()
    is_near_end = False
    time_left = 0
    # Check if right before epoch end
    if now_ts >= (curr_epoch_end_ts - check_interval):
      time_left = (curr_epoch_end_ts + check_interval) - now_ts
      is_near_end = True
    # Check if right after epoch start
    elif now_ts <= (curr_epoch_start_ts + check_interval):
      time_left = (curr_epoch_start_ts + check_interval) - now_ts
      is_near_end = True
    # endif near epoch end
    return (is_near_end, time_left) if return_time_left else is_near_end

  def __should_postpone_version_check(self):
    """Checks if the version check should be postponed"""
    if self.time() - self.__update_monitor_startup_time < self.cfg_delayed_version_check:
      self.P("Postponing version check for more {:.1f} seconds...".format(
        self.cfg_delayed_version_check - (self.time() - self.__update_monitor_startup_time)
      ))
      return True
    if self.is_supervisor_node and self.cfg_delay_restart_on_oracle:
      is_near_end, time_left = self.is_near_epoch_end(return_time_left=True)
      if is_near_end:
        log_msg = f"Postponing version check for another {time_left:.1f} seconds"
        log_msg += f" due to oracle being too close to epoch end!"
        self.P(log_msg)
        return True
      # endif is near end
    # endif supervisor node and delay restart on oracle
    return False

  def __maybe_config_supervisor_restart_offset(self):
    """
    Draw the running time after which a supervisor node restarts itself, and log it.

    Only on a supervisor node. The offset is 36 hours plus a random number of seconds below 36 hours, so
    supervisors that started together do not restart together. When the restart would fall within 30 minutes
    of the end of the current epoch (compared by time of day), 3 hours are added. The offset is kept for
    ``needs_forced_restart`` and logged in one line.

    Returns
    -------
    None

    Notes
    -----
    The line is logged at every start with the offset in force, shift included. Before, it was logged only
    when the shift applied, so the offsets of a fleet could not be compared from the logs.

    Examples
    --------
    >>> self.__maybe_config_supervisor_restart_offset()   # on_init()
    >>> 36 * 3600 <= self.__restart_offset < 75 * 3600
    True
    """
    if not self.is_supervisor_node:
      return
    self.__restart_offset = 36 * 3600 + self.np.random.randint(0, 36 * 3600)  # 36 hours + random
    restart_time = self.time() + self.__restart_offset
    restart_time_normalized = restart_time % (24 * 3600)
    offset = 30 * 60  # 30 minutes offset
    upper_bound_normalized = (self.netmon.epoch_manager.get_current_epoch_end().timestamp() + offset) % (24 * 3600)
    lower_bound_normalized = (self.netmon.epoch_manager.get_current_epoch_end().timestamp() - offset) % (24 * 3600)

    if restart_time_normalized < upper_bound_normalized and restart_time_normalized > lower_bound_normalized:
      self.__restart_offset += 3 * 3600  # add 3 hours to the offset
    # endif restart time is within the epoch bounds
    # At every start and after the shift, so the logged value is the one that decides the restart; before,
    # only a shifted offset was logged.
    self.P("Supervisor node restart offset configured to {} seconds".format(self.__restart_offset))
    return

  def __get_config_startup_as_base64(
    self, 
    compress=True, 
  ):
    """Loads the config_startup.json file and generates a base64 encoded string"""
    config_file = self.log.config_file
    if not os.path.isfile(config_file):
      raise ValueError("Config file '{}' not found!".format(config_file))
    self.P("Loading and sending config file {}".format(config_file))
    with open(config_file, 'r') as f:
      str_config = f.read()
    str_b64 = self.string_to_base64(str_config, compress=compress)
    return str_b64
  
  def _send_config_payload(self):
    # TODO: upgrade this method to send the config payload to the target_id with simmetric encrypton
    #       and decryption on the other side (the initiator or "target_id" side)
    str_config_startup_b64 = self.__get_config_startup_as_base64()
    result = self.add_payload_by_fields(
      config_startup=str_config_startup_b64,      
    )
    return
  
  
  def __validate_config(self, dct_config):
    """Validates the config_startup.json file"""
    is_ok = True
    mandatory_keys = self.ct.CONFIG_STARTUP_MANDATORY_KEYS
    for k in mandatory_keys:
      if (k not in dct_config) or (dct_config[k] is None):
        is_ok = False
      elif isinstance(dct_config[k], (list, str, dict)) and len(dct_config[k]) == 0:
        is_ok = False
    # endfor mandatory keys
    return is_ok
  
  
  def __save_config_startup(
    self, 
    str_input : str, 
    decompress=True,
  ):
    """Saves the config_startup.json file from a base64 encoded string or straight json"""
    config_file = self.log.config_file
    self.P("Saving received config in {}".format(config_file))

    is_ok = True
    fail_reason = None

    if str_input.startswith('{'):
      str_json = str_input
    else:
      str_json = self.base64_to_str(str_input, decompress=decompress)
    try:
      dct_config = self.json_loads(str_json)
      is_ok = True
    except Exception as e:
      is_ok = False
      fail_reason = str(e)

    # now validate that the received config contains the required fields
    if is_ok:
      is_ok = self.__validate_config(dct_config)
      if not is_ok:
        fail_reason = "Validation failed! Missing mandatory keys or wrong value types."
    # endif validation

    if is_ok:
      with open(config_file, 'w') as f:
        f.write(str_json)
      self.P("Node config saved OK!", boxed=True, box_char='*')
    else:
      self.P("Node config save failed: {}".format(fail_reason), color='r')
    return
  
  def _process_config_payload(self, data):
    # TODO: upgrade this method to decrypt the config payload received from the other side
    #       and update the local config with the received values
    if isinstance(data, dict):
      str_data = self.safe_json_dumps(data)
    elif isinstance(data, str):
      str_data = data
    else:
      raise ValueError("Invalid data type: {}".format(type(data)))
    self.__save_config_startup(str_input=str_data)
    return
  
  def _send_whitelist_payload(self):
    lst_allowed = self.bc.get_whitelist()
    result = self.add_payload_by_fields(
      ee_whitelist=lst_allowed,      
    )
    return
  
  
  def _send_pipelines_payload(self):
    my_pipelines = self.node_pipelines
    self.P(f"Sending {len(my_pipelines)} pipelines req by '{self.modified_by_id}' <{self.modified_by_addr}>...")
    result = self.add_payload_by_fields(
      ee_pipelines=self.node_pipelines,
      ee_is_encrypted=True,      
    )
    return
  
  
  ###

  def on_command(self, data, **kwargs):
    self.P("UPDATE_MONITOR on {} received:\nFROM: '{}' <{}>\nINIT:  '{}' <{}>\nDATA:  '{}'".format(
      self.modified_by_id, self.modified_by_addr,
      self.initiator_id, self.initiator_addr,
      self.eeid, 
      str(data)[:100]
    ))
    command = 'UPDATE_CHECK'
    target_id = None
    if isinstance(data, dict):
      data = {k.upper():v for k,v in data.items()}
      # target_id = data.get('TARGET_ID') # Obsolete
      command = data.get('COMMAND', "UPDATE_CHECK").upper()

    if command == 'UPDATE_CHECK': 
      self.P("Running on-demand git ver check and validation {} ...".format(
        self._update_monitor_count)
      )
      self._process_update_check()
    #end update_check command
    
    elif command == 'GET_CONFIG':
      self.P("Running on-demand config send...")
      self._send_config_payload()
    #end get_config command
    
    elif command == 'SAVE_CONFIG':
      self.P("Running on-demand config saving...")
      data = data.get('DATA') 
      self._process_config_payload(data=data)
    #end save_config command      
    
    elif command == 'GET_WHITELIST':
      self.P("Running on-demand whitelist request ...")
      self._send_whitelist_payload()
      
    elif command == 'GET_PIPELINES':
      self.P("Running on-demand pipelines request ...")
      self._send_pipelines_payload()
    #endif commands
    return


  def needs_forced_restart(self):
    if self.__restart_offset and self.get_node_running_time() > self.__restart_offset:
      return True

    if self.cfg_force_restart_after is None:
      return False
    elif self.get_node_running_time() > self.cfg_force_restart_after:
      if self.get_node_running_time() <= 24 * 3600:
        self.P(
          f"Forced restart required after {self.cfg_force_restart_after}s on node already running for {self.get_node_running_time()}s. Please check your configuration!", 
          color='r'
        )
      return True
    return False
  
    
  

  def get_int_ver(self, ver):
    try:
      digits = [int(x) for x in ver.split('.')]
      int_ver = 0
      for i, digit in enumerate(reversed(digits)):
        int_ver += (1000 ** i) * digit
    except:
      str_error = self.trace_info()
      msg = "Error decoding version string: {}\n{}".format(ver, str_error)
      self.P(msg, color='r')
      raise ValueError("`get_int_ver FAILED: " + msg)
    return int_ver

  def get_version_from_raw(self, resp):
    """
    Assume the response is a string with the version in the format:
    version="__VER__"

    Parameters
    ----------
    resp : str
        The response string

    Returns
    -------
    str
        The version string.
    """
    ver = resp.split('=')[1]
    ver = ver.rstrip().lstrip().replace('"','').replace("'", '')
    return ver

  def get_version_from_yaml(self, resp):
    """
    Parse the response as a yaml file and extract the version from the release tag.
    The response is expected to be in the format:
    application:
      envs:
        - name: staging
          version: "__VER__"
          info: "..."
        - name: production
          version: "__VER__"
          info: "..."
        ...

    Parameters
    ----------
    resp : str
        The response string

    Returns
    -------
    str
        The version string.
    """
    dct = self.yaml.safe_load(resp)
    lst_releases = dct["application"]["envs"]
    release = [x for x in lst_releases if x["name"] == self.cfg_release_tag][0]
    ver = release["version"]
    ver = ver.rstrip().lstrip().replace('"','').replace("'", '')

    return ver

  def get_git_server_version(self):
    """Fetch the server version with a 60-second connect/read timeout.

    Public sources work without a token. A private source can use a locally
    configured token whose value is removed from diagnostics.

    Parameters
    ----------
    None

    Returns
    -------
    str or None
        Parsed version, or None when the request or version parsing fails.

    Examples
    --------
    >>> monitor.get_git_server_version()  # doctest: +SKIP

    Notes
    -----
    An absent token or a recognized placeholder leaves the Authorization
    header unset. The configured URL and error text are masked for diagnostics.
    Response excerpts are masked before applying the 100-character limit.
    """
    ver = None
    branch = self.docker_branch if self.runs_in_docker else self.log.git_branch
    token = _update_token(self)
    url0 = self.cfg_version_url
    if isinstance(url0, str) and url0.startswith('http'):
      if '{}' in url0:
        url0 = url0.format(branch)
      # Keep enough diagnostics to identify the update route while hiding its credential.
      safe_url = redact_command(url0, {}, extra_values=(token,))
      resp = None
      try:
        headers = {}
        if token not in [None, "", "git_version_access_token", "token_for_accessing_private_repositories"]:
          headers = {'Authorization': 'token ' + token}      
        # Log header names and indicate that the value was intentionally masked.
        safe_headers = {name: REDACTED for name in headers}
        self.P("Retrieving version with url: {} and headers: {}".format(safe_url, safe_headers))
        resp0 = self.requests.get(url0, headers=headers, timeout=60)
        status_code = resp0.status_code
        resp = resp0.content.decode()
        self.P("Retrieved for `{}:{}` status: {} data:\n{}".format(
          "docker" if self.runs_in_docker else "git-src", branch,
          status_code,
          redact_command(resp, {}, extra_values=(token,))[:100].replace('\n', ' '))
        )
        if resp0.status_code == 200:
          if self.cfg_use_yaml:
            ver = self.get_version_from_yaml(resp)
          else:
            ver = self.get_version_from_raw(resp)
        else:
          # Keep the failure status without returning arbitrary response contents to node logs.
          self.P("Failed to retrieve version with url:{}, headers:{}. Response status: {}".format(
            safe_url, safe_headers, status_code), color='r'
          )
      except Exception as exc:
        # Request failures can quote locally supplied credentials.
        safe_error = redact_command(str(exc), {}, extra_values=(token,))
        self.P("Exception while retrieving version with url:{}, exception: {}".format(safe_url, safe_error), color='r')
    else:
      # A skipped check has no reason to display configured authentication.
      self.P("Skipping version check because no HTTP update URL is configured.", color='r')
    return ver  
  
  
  def _maybe_raise_failed_update_alert_and_save(self, prev_ver, new_ver):
    stored_prev_ver = self.__state.get('last_prev')
    stored_new_ver = self.__state.get('last_new')
    stored_update_time = self.__state.get('last_update')
    send_notif = False
    str_time = self.time_to_str()
    if prev_ver == stored_prev_ver and new_ver == stored_new_ver:
      msg = f"{self._signature} detected a previous FAILED update attempt on {stored_update_time}. "
      send_notif = True
    else:
      msg = f"Saving update initiation for prev:{prev_ver} new:{new_ver} at {str_time}"
    self.P(msg, color='r' if send_notif else None)
    self.__state['last_prev'] = prev_ver
    self.__state['last_new'] = new_ver
    self.__state['last_update'] = str_time
    self.cacheapi_save_json(self.__state)
    if send_notif:
      self._create_abnormal_notification(
        msg=msg,
      )
      self.add_payload_by_fields(
        status=msg,
        is_alert=True,
        is_new_raise=True,
      )
    return


  def _process_update_check(self):
    needs_restart = False
    self._update_monitor_count += 1
    
    if self.__should_postpone_version_check():
      return
    
    branch = self.docker_branch if self.runs_in_docker else self.log.git_branch
    url0 = self.cfg_version_url

    # Do not include an update credential in status, including one embedded in a URL.
    safe_url = redact_command(url0, {}, extra_values=(_update_token(self),))
    self.P("Running git ver check{} at {} runnig time. Forced restart: {}. YAML: {}. URL/Branch: {} / {}".format(
      self._update_monitor_count, self.get_node_running_time_str(), self.needs_forced_restart(), self.cfg_use_yaml,
      safe_url, branch
    ))
    server_ver = self.get_git_server_version()
    self.P("  Received: {}".format(server_ver))
    
    if not self.__logo:
      msg = "============================================================\n"
      msg+= "Running git ver check and validation {} received: {}\n".format(
        self._update_monitor_count, server_ver)
      msg+= "============================================================"   
      self.__logo = True
      self.P("Initial version check\n{}".format(msg))
    #endif log info 
    
    local_ver = self.ee_ver
    if server_ver is None:
      self.__failed_download = True
    else:
      self.__failed_download = False
      i_sver = self.get_int_ver(server_ver)
      i_lver = self.get_int_ver(local_ver)      
      if local_ver != server_ver:
        msg = "Current version {}({}) differs from server '{}' ver {}({}).".format(
          local_ver, i_lver,
          self.log.git_branch,
          server_ver, i_sver,
        )
              
        if self.__restart_inititated:
          self.P("WARNING: E2 restart already initiated at {}".format(self.__restart_inititated_time), color='r')
        elif i_sver > i_lver:
          full_msg = "Local version is below server version. E2 update is required! {}".format(msg)
          if self.cfg_restart_on_behind:
            full_msg = "Restarting E2 initiated for auto-update: " + full_msg
          # endif restart on behind
          self.P(full_msg, color='r')
          self.add_payload_by_fields(
            local_ver=local_ver,
            server_ver=server_ver,
            message=full_msg,
            status=msg + " INITIATED",
            is_alert=True,
            is_new_raise=True,
            restart_initiated=self.cfg_restart_on_behind,
            restart_now=False,
            forced_restart=False,
            forced_restart_running_time=self.get_node_running_time_str(),
          )
          # now save the update initiation and check for potential previous failed update
          self._maybe_raise_failed_update_alert_and_save(prev_ver=local_ver, new_ver=server_ver)

          if self.cfg_restart_on_behind:
            needs_restart = True
          # endif restart on behind
        else:
          self.P("{} Local version is synced or better than server. All good.".format(msg))
        #endif server version is higher or lower
      #endif versions differs
    #endif server version is None

    
    if needs_restart or self.needs_forced_restart():
      msg = UpdateCt.VERSION_RESTART if needs_restart else UpdateCt.FORCED_RESTART
      self.P(f"INITIATING NODE REBOOT DUE TO <{msg}>...", color='r', boxed=True, box_char='*')
      skip = False
      
      if not self.needs_forced_restart() and (self.cfg_working_hours is None or len(self.cfg_working_hours) == 0):
        # now we need to wait as this instance is configured to restart at first sign!
        # we dont wait if the instance is configured to restart at certain uptime and is outside working hours
        t_start = self.time()
        build_delay = int(self.cfg_build_delay // 2 + self.np.random.randint(1, self.cfg_build_delay // 2))
        sleep_time = max(build_delay // 30, 10)
        while (self.time() - t_start) <= build_delay:                
          shown = False
          if skip:
            break
          t_sleep = self.time()
          while (self.time() - t_sleep) <= sleep_time:
            if self.done_loop:
              self.P("EXTERNAL STOP RECEIVED. EXITING...", color='r', boxed=True, box_char='*')
              skip = True
              break
            elapsed = self.time() - t_start
            remaining = build_delay - elapsed                  
            self.sleep(0.1)
            if not shown:
              self.P("Delayed RESTART in {:.1f}s ...".format(remaining), color='r', boxed=True, box_char='*')                
              shown = True
            #display first iter
          #endwhile delay in delay :)
        #endwhile delay
      #endif working hours if around the clock
      
      if not skip or self.needs_forced_restart():
        use_reboot = self.cfg_reboot_on_restart
        if use_reboot:
          self.cmdapi_restart_current_box()
        else:
          self.cmdapi_stop_current_box()
        #endif use restart
        self.__restart_inititated = True
        self.__restart_inititated_time = self.time_to_str()
        status = "E2 Node reboot initiated at {} based on `{}`".format(
          self.__restart_inititated_time,
          msg,
        )
        self.add_payload_by_fields(
          local_ver=local_ver,
          server_ver=server_ver,
          message=status,
          status=msg,
          is_alert=True,
          is_new_raise=True,
          restart_initiated=self.cfg_restart_on_behind,
          restart_now=True,
          forced_restart=self.needs_forced_restart(),
          forced_restart_running_time=self.get_node_running_time_str(),                      
        )
        self.P(status, color='r', boxed=True, box_char='*')
      #endif skip restart due to external stop
    #endif needs restart

    if self.__failed_download:
      self.P("WARNING: version check failed!", color='r')    
    
    return


  def process(self):
    self._process_update_check()
    return
