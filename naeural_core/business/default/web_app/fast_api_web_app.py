import importlib
import os
import shutil
import tempfile
import inspect
import time
import threading
import queue

from jinja2 import Environment, FileSystemLoader

from naeural_core.business.base.web_app.base_web_app_plugin import BaseWebAppPlugin as BasePlugin
from naeural_core.utils.uvicorn_fast_api_ipc_manager import get_server_manager
from naeural_core.utils.fastapi_utils import PostponedRequest

#TODO: move __sign and __get_response from dauth_manager to base_web_app_plugin or fastapi_web_app or utils
#  all responses should contain the data from __get_response

__VER__ = '0.0.0'

DEFAULT_REQUEST_TIMEOUT = 2 * 60  # seconds
DEFAULT_MAX_INCOMING_REQUESTS = 1000
REQUEST_MONITOR_RESTART_MIN_BACKOFF_S = 0.5
REQUEST_MONITOR_RESTART_MAX_BACKOFF_S = 30.0
INCOMING_DROP_LOG_INTERVAL_S = 5.0
DEFAULT_MAX_REQUEST_MONITOR_RESTART_RETRIES = 10
DEFAULT_PROCESS_BUDGET_MS = 20
DEFAULT_MAX_INCOMING_PER_LOOP = 10
DEFAULT_MAX_POSTPONED_PER_LOOP = 10

_CONFIG = {
  **BasePlugin.CONFIG,
  'TUNNEL_ENGINE_ENABLED': True,

  'ENDPOINTS': [],
  'ASSETS': None,
  'JINJA_ARGS': {},
  'TEMPLATE': 'basic_server',

  'API_TITLE': None,  # default is plugin signature
  'API_SUMMARY': None,  # default is f"FastAPI created by {plugin signature}"
  'API_DESCRIPTION': None,  # default is plugin docstring
  'API_IDENTIFIER': None,

  'PAGES': [],
  'STATIC_DIRECTORY': 'assets',
  'DEFAULT_ROUTE': None,

  # In case of wrapped response, the response will be wrapped in a json with 2 keys:
  # 'result' and 'node_addr', where 'result' is the actual response and 'node_addr' is the node address
  # In case of raw response, the response will be the actual response provided by the endpoint method.
  # The default is 'WRAPPED'.
  'RESPONSE_FORMAT': 'WRAPPED',

  "LOG_REQUESTS": False,

  "REQUEST_TIMEOUT": DEFAULT_REQUEST_TIMEOUT,
  # Longest wait in the incoming queue, in seconds. A request that waited longer is
  # answered with a 503 instead of running its endpoint. None or 0 means
  # REQUEST_TIMEOUT, after which the HTTP side has already stopped waiting.
  "MAX_QUEUE_WAIT": None,
  "MAX_INCOMING_REQUESTS": DEFAULT_MAX_INCOMING_REQUESTS,
  "MAX_REQUEST_MONITOR_RESTART_RETRIES": DEFAULT_MAX_REQUEST_MONITOR_RESTART_RETRIES,

  # Main-loop request budgeting. Set to 0 to disable.
  "PROCESS_BUDGET_MS": DEFAULT_PROCESS_BUDGET_MS,
  "MAX_INCOMING_PER_LOOP": DEFAULT_MAX_INCOMING_PER_LOOP,
  "MAX_POSTPONED_PER_LOOP": DEFAULT_MAX_POSTPONED_PER_LOOP,
  "FAIR_SCHEDULING": True,

  'PROCESS_DELAY': 0,

  # Profiling knobs (propagated into the generated uvicorn app).
  # `PROFILE_RATE` is the fraction of requests (0..1) that will be profiled.
  'PROFILE_RATE': 1.0,
  # Log aggregated timings every N seconds (0 disables periodic logs).
  'PROFILE_LOG_INTERVAL': 10 * 60,
  # If true, allow request timing debug logging.
  'PROFILE_LOG_PER_REQUEST': True,
  # If true, include detailed per-stage averages in periodic logs.
  'PROFILE_LOG_DETAILED': True,
  # If true, emit request timing debug logs in batches.
  'DEBUG_TIMINGS': True,
  # Emit one timing debug log per N profiled requests.
  'DEBUG_TIMINGS_STEPS': 5,

  # No suppression of logs after interval
  "SUPRESS_LOGS_AFTER_INTERVAL": None,

  'VALIDATION_RULES': {
    **BasePlugin.CONFIG['VALIDATION_RULES']
  },
}


class FastApiWebAppPlugin(BasePlugin):
  """
  A plugin which exposes all of its methods marked with @endpoint through
  fastapi as http endpoints.

  The @endpoint methods can be triggered via http requests on the web server
  and will be processed as part of the business plugin loop.
  """

  CONFIG = _CONFIG
  PRIVATE_INFERENCE_REDACTED_EXCEPTIONS = True
  # Older Edge versions probe this capability for the legacy instance.
  PHISHOPS_REDACTED_EXCEPTIONS = True
  
  @property
  def api_title(self):
    return repr(self.cfg_api_title or self.get_signature())
  
  @property
  def uvicorn_server_started(self):
    return self.__uvicorn_server_started

  def get_request_timeout(self):
    configured_request_timeout = self.cfg_request_timeout
    if not isinstance(configured_request_timeout, (int, float)):
      return None
    numeric_timeout = float(configured_request_timeout)
    if numeric_timeout <= 0:
      return None
    return numeric_timeout
  
  def get_max_queue_wait(self):
    request_timeout = self.get_request_timeout()
    configured_value = self.cfg_max_queue_wait
    if not isinstance(configured_value, (int, float)) or configured_value <= 0:
      return request_timeout
    if request_timeout is None:
      return float(configured_value)
    return min(float(configured_value), request_timeout)

  def get_max_incoming_requests(self):
    configured_value = self.cfg_max_incoming_requests
    if not isinstance(configured_value, int):
      return DEFAULT_MAX_INCOMING_REQUESTS
    if configured_value < 1:
      return 1
    return configured_value
  
  def get_max_request_monitor_restart_retries(self):
    configured_value = self.cfg_max_request_monitor_restart_retries
    if not isinstance(configured_value, int):
      return DEFAULT_MAX_REQUEST_MONITOR_RESTART_RETRIES
    if configured_value < 0:
      return 0
    return configured_value

  def get_process_budget_s(self):
    configured_value = self.cfg_process_budget_ms
    if not isinstance(configured_value, (int, float)):
      return None
    if configured_value <= 0:
      return None
    return float(configured_value) / 1000.0

  def get_max_incoming_per_loop(self):
    configured_value = self.cfg_max_incoming_per_loop
    if not isinstance(configured_value, int):
      return None
    if configured_value <= 0:
      return None
    return configured_value

  def get_max_postponed_per_loop(self):
    configured_value = self.cfg_max_postponed_per_loop
    if not isinstance(configured_value, int):
      return None
    if configured_value <= 0:
      return None
    return configured_value

  def _idle_loop_wait(self):
    """
    Idle wait for a web app: none while its server starts or requests are pending.

    Narrows the base ``IDLE_LOOP_WAIT`` hook so a web app that opted in only blocks on
    ``_loop_wakeup`` when it truly has nothing to do. Bringing uvicorn up (the plugin loop polls the
    start commands of a first start or of a restart) and working through queued or postponed requests
    can take several laps, and nothing sets the wake-up event between those laps: the request monitor
    sets it only when a request arrives. In those states the loop therefore keeps its normal rate. Web
    apps that keep the default ``IDLE_LOOP_WAIT`` of 0 are not affected.

    Returns
    -------
    float or int
      Seconds the next lap may wait for a wake-up: the configured ``IDLE_LOOP_WAIT``, or 0 to keep the
      normal loop rate.

    Examples
    --------
    >>> app._idle_loop_wait()   # IDLE_LOOP_WAIT=0.25, server up, start commands done, nothing queued
    0.25
    >>> app._idle_loop_wait()   # same app with one request in the incoming queue
    0
    """
    # The configured IDLE_LOOP_WAIT; 0 means this web app did not opt in and the checks below are moot.
    wait = super(FastApiWebAppPlugin, self)._idle_loop_wait()
    # Start-up and queued or postponed requests keep the normal loop rate.
    # start_commands_finished is reset by every server restart (reload, pause/resume).
    if wait and (not self.uvicorn_server_started or not all(self.start_commands_finished)
                 or self._incoming_requests or self.postponed_requests):
      # Work pending for the loop itself: no idle wait, the next lap comes after the normal sleep.
      return 0
    # Nothing pending: the lap may block for up to `wait` seconds, ended early by a request, input, command,
    # config change or stop.
    return wait

  def get_debug_timings_steps(self):
    configured_value = self.cfg_debug_timings_steps
    if not isinstance(configured_value, int):
      return 5
    if configured_value <= 0:
      return 1
    return configured_value

  @staticmethod
  def cap_chunk_size(chunk_size):
    min_chunk_size = 128 * 1024
    default_chunk_size = 1024 * 1024
    max_chunk_size = 8 * 1024 * 1024
    if not isinstance(chunk_size, (int, float)):
      return default_chunk_size
    int_chunk_size = int(chunk_size)
    if int_chunk_size < min_chunk_size:
      return min_chunk_size
    if int_chunk_size > max_chunk_size:
      return max_chunk_size
    return int_chunk_size

  @staticmethod
  def endpoint(
      func=None, *,
      method="get",
      require_token=False,
      streaming_type=None,
      chunk_size=1024 * 1024,
      forward_accepted_status=False,
  ):
    """Mark a plugin method as an HTTP endpoint.

    Record the method, authentication, streaming and HTTP status options
    for the template that generates its route.

    Parameters
    ----------
    func : callable or None
        The plugin method, or None while the decorator awaits a method.
    method : str
        HTTP method (e.g. "get", "post").
    require_token : bool
        Whether this endpoint should require a Bearer token.
    streaming_type : str or None
        Type of streaming: "upload", "download", or None for regular endpoints.
    chunk_size : int or float
        Streaming chunk size in bytes. The default is 1 MiB. Numeric
        sizes are clamped to 128 KiB through 8 MiB.
    forward_accepted_status : bool
        Set HTTP 202 when a regular POST returns an explicit accepted status.
        The response body is kept intact. Default False.

    Returns
    -------
    callable
        The registered endpoint or the decorator that registers it.

    Raises
    ------
    ValueError or OverflowError
        A numeric chunk size is not finite and cannot be converted to int.

    Examples
    --------
    >>> @FastApiWebAppPlugin.endpoint(method="post", forward_accepted_status=True)
    ... def submit(self):
    ...   return {"status_code": 202}

    Notes
    -----
    The method remains a normal callable. The generated route only uses
    the 202 opt-in for a regular POST with an explicit accepted status.
    """
    if func is None:
      def wrapper(func):
        """Apply captured endpoint options to the decorated plugin method.

        Forward the selected settings to the same registration helper.

        Parameters
        ----------
        func : callable
          Function decorated with the captured options.

        Returns
        -------
        callable
          The method after endpoint metadata has been attached.

        Examples
        --------
        >>> wrapper(submit)  # doctest: +SKIP

        Notes
        -----
        The wrapper runs at decoration time. It does not wrap the request
        handler at call time.
        """
        # Preserve all selected options when the decorator was called with keywords.
        return FastApiWebAppPlugin.endpoint(
          func, method=method, require_token=require_token,
          streaming_type=streaming_type, chunk_size=chunk_size,
          forward_accepted_status=forward_accepted_status,
        )

      return wrapper

    func.__endpoint__ = True
    if isinstance(method, str):
      method = method.lower()
    func.__http_method__ = method
    func.__require_token__ = require_token
    func.__streaming_type__ = streaming_type
    func.__chunk_size__ = FastApiWebAppPlugin.cap_chunk_size(chunk_size)
    # Carry the endpoint's explicit opt-in through to the generated HTTP route.
    func.__forward_accepted_status__ = forward_accepted_status
    return func


  def get_web_server_path(self):
    return self.script_temp_dir

  def get_package_base_path(self, package_name):
    """
    Return the file path of an installed package parent directory.
    This method was copied from the _PluginsManagerMixin class from ratio1 SDK.

    Parameters
    ----------
    package_name : str
        The name of the installed package.

    Returns
    -------
    str
        The path to the package parent.
    """
    spec = importlib.util.find_spec(package_name)
    if spec is not None and spec.submodule_search_locations:
      return os.path.dirname(spec.submodule_search_locations[0])
    else:
      self.P("Package '{}' not found.".format(package_name), color='r')
    return None

  def validate_static_directory(self):
    """
    Validate the `STATIC_DIRECTORY` value.
    This will check if the value is trying to reference a restricted directory.
    """
    # Creating a temporary directory to check if the static directory is valid
    tmp_directory = tempfile.mkdtemp()
    static_directory = self.cfg_static_directory

    full_path = os.path.join(tmp_directory, static_directory)
    # Check if the full path is a subdirectory of the temporary directory
    if not full_path.startswith(tmp_directory):
      # If the full path is not a subdirectory of the temporary directory, it is invalid
      self.add_error(f"Invalid `STATIC_DIRECTORY`: {static_directory}")
    # endif path is restricted
    # Clean up the temporary directory
    os.rmdir(tmp_directory)
    return

  def validate_default_route(self):
    """
    Validate the `DEFAULT_ROUTE` value.
    It should be a valid URL path if specified.

    """
    default_route = self.cfg_default_route
    if default_route is None:
      # If not provided, return without validation
      return

    if not isinstance(default_route, str):
      self.add_error(f"Invalid `DEFAULT_ROUTE`: {default_route}. It should be a string")
      return

    if not default_route.startswith('/'):
      self.add_error(f"Invalid `DEFAULT_ROUTE`: {default_route}. It should start with '/'")
    # endif default route is invalid
    return

  def initialize_assets(self, src_dir, dst_dir, jinja_args):
    """
    Initialize and copy fastapi assets, expanding any jinja templates.
    All files from the source directory are copied to the
    destination directory with the following exceptions:
      - are symbolic links are ignored
      - files named ending with .jinja are expanded as jinja templates,
        .jinja is removed from the filename and the result copied to
        the destination folder.
    This maintains the directory structure of the source folder.
    In case src_dir is None, only the jinja templates are expanded.

    Parameters
    ----------
    src_dir: str or None, path to the source directory
    dst_dir: str, path to the destination directory
    jinja_args: dict, jinja keys to use while expanding the templates

    Returns
    -------
    None
    """
    self.prepared_env['PYTHONPATH'] = '.:' + os.getcwd() + ':' + self.prepared_env.get('PYTHONPATH', '')

    super(FastApiWebAppPlugin, self).initialize_assets(src_dir, dst_dir, jinja_args)

    package_base_path = self.get_package_base_path('naeural_core')
    if package_base_path is None:
      self.P("Skipping `main.py` rendering, package 'naeural_core' not found.", color='r')
      self.failed = True
      return
    # endif package base path not found
    static_directory = self.jinja_args.get('static_directory')

    if self.cfg_template is not None:
      env = Environment(loader=FileSystemLoader(package_base_path))

      # make sure static directory folder exists
      os.makedirs(self.os_path.join(dst_dir, static_directory), exist_ok=True)

      # Finally render main.py
      template_dir = self.os_path.join('naeural_core', 'business', 'base', 'uvicorn_templates')
      app_template = self.os_path.join(template_dir, f'{self.cfg_template}.j2')
      # env.get_template expects forward slashes, even on Windows.
      app_template = app_template.replace(os.sep, '/')
      app_template = env.get_template(app_template)
      rendered_content = app_template.render(jinja_args)

      with open(self.os_path.join(dst_dir, 'main.py'), 'w') as f:
        f.write(rendered_content)
    # endif render main.py

    # Here additional generic assets can be added if needed
    favicon_path = self.os_path.join(package_base_path, 'naeural_core', 'utils', 'web_app', 'favicon.ico')
    favicon_dst = self.os_path.join(dst_dir, static_directory, 'favicon.ico')
    if self.os_path.exists(favicon_path):
      self.P(f'Copying favicon from {favicon_path} to {favicon_dst}')
      os.makedirs(self.os_path.dirname(favicon_dst), exist_ok=True)
      shutil.copy2(favicon_path, favicon_dst)
    # endif favicon exists

    return

  def __register_custom_code_endpoint(self, endpoint_name, endpoint_method, endpoint_base64_code, endpoint_arguments):
    # First check that there is not any attribute with the same name
    import inspect
    existing_attribute_names = (name for name, _ in inspect.getmembers(self))
    if endpoint_name in existing_attribute_names:
      raise Exception("The endpoint name '{}' is already in use.".format(endpoint_name))

    custom_code_method, errors, warnings = self._get_method_from_custom_code(
      str_b64code=endpoint_base64_code,
      self_var='plugin',
      method_arguments=["plugin"] + endpoint_arguments
    )

    if errors is not None:
      raise Exception("The custom code failed with the following error: {}".format(errors))

    if len(warnings) > 0:
      self.P("The custom code generated the following warnings: {}".format("\n".join(warnings)))

    # Now register the custom code method as an endpoint
    import types
    setattr(
      self, endpoint_name, types.MethodType(
        FastApiWebAppPlugin.endpoint(
          custom_code_method, method=endpoint_method
        ), self
      )
    )
    return


  def _init_endpoints(self) -> None:
    """Build route metadata from configured and decorated endpoints.

    Register custom-code endpoints, discover marked bound methods and pass
    their signatures and options to the web server template.

    Parameters
    ----------
    None

    Returns
    -------
    None
      Endpoint methods and route metadata are stored on the plugin.

    Raises
    ------
    ValueError
      A token-protected method's first named argument is not token.
    IndexError
      A token-protected method has no named argument.
    AttributeError
      An endpoint marker was supplied without its required route metadata.

    Examples
    --------
    >>> plugin._init_endpoints()  # doctest: +SKIP

    Notes
    -----
    The template receives the streaming mode and the opt-in for forwarding
    an explicit accepted status. An endpoint without the opt-in keeps its
    normal HTTP status.
    """
    import inspect
    self._endpoints = {}
    jinja_args = []

    # Check for custom endpoints sent remotely.
    # These do not include any endpoints that serve static files or html pages.
    configured_endpoints = self.cfg_endpoints or []
    for dct_configured_endpoint in configured_endpoints:
      endpoint_name = dct_configured_endpoint.get('NAME', None)
      endpoint_method = dct_configured_endpoint.get('METHOD', "get")
      endpoint_base64_code = dct_configured_endpoint.get('CODE', None)
      endpoint_arguments = dct_configured_endpoint.get('ARGS', None)
      self.__register_custom_code_endpoint(
        endpoint_name=endpoint_name,
        endpoint_method=endpoint_method,
        endpoint_base64_code=endpoint_base64_code,
        endpoint_arguments=endpoint_arguments,
      )
    # endfor configured endpoints

    def _filter(obj):
      try:
        return inspect.ismethod(obj)
      except Exception as _:
        pass
      return False

    for name, method in inspect.getmembers(self, predicate=_filter):
      if not hasattr(method, '__endpoint__'):
        continue

      self._endpoints[name] = method
      http_method = method.__http_method__
      require_token = getattr(method, '__require_token__', False)
      streaming_type = getattr(method, '__streaming_type__', None)
      chunk_size = getattr(method, '__chunk_size__', 1024 * 1024)

      signature = inspect.signature(method)
      doc = method.__doc__ or ''
      has_kwargs = any([
        param.kind is inspect.Parameter.VAR_KEYWORD
        for param in signature.parameters.values()
      ])
      non_kw_params = [
        param for param in signature.parameters.values()
        if param.kind is not inspect.Parameter.VAR_KEYWORD
      ]
      all_params = [param.name for param in non_kw_params]
      all_args = [str(param) for param in non_kw_params]

      # Handle token parameter filtering as before
      if not require_token:
        args = all_args
        params = all_params
      else:
        if all_params[0] != 'token':
          raise ValueError(f"First parameter of method {name} must be 'token' if require_token is True.")
        params = all_params[1:]
        args = all_args[1:]

      jinja_args.append({
        'name': name,
        'method': http_method,
        'args': args,
        'params': params,
        'endpoint_doc': doc,
        'require_token': require_token,
        'has_kwargs': has_kwargs,
        'streaming_type': streaming_type,
        'chunk_size': chunk_size,
        # An unmarked endpoint keeps its default HTTP status even if its payload has a status_code field.
        'forward_accepted_status': method.__forward_accepted_status__,
      })

      streaming_info = f" (streaming: {streaming_type})" if streaming_type else ""
      str_function = f"{name}({', '.join(args)})"
      self.P(
        f"Registered endpoint {str_function} with method {http_method}{streaming_info}. Require token: {require_token}")

    self._node_comms_jinja_args = jinja_args
    return

  def on_init(self):
    """
    Start the plugin: register its endpoints, start the local process manager, then start the web server.

    The endpoints are registered first. A process manager is started on the loopback interface at a free
    port; it holds the two queues through which the web server process and this plugin exchange requests and
    answers. The request buffers, the monitor's state and the profiling counters are created, the base start
    renders and launches the web server, and the request monitor thread starts last.

    Returns
    -------
    None

    Notes
    -----
    The manager's key is 32 random bytes written as hex text, new at every start. The web server gets it
    through its rendered template (``manager_auth``), in a private temporary folder. Before, the key was the
    same constant on every node, in the source and in the log, while the key is the only check the manager
    makes before it unpickles what a local client sends.

    Examples
    --------
    >>> plugin.on_init()
    >>> len(plugin.manager_auth), plugin.manager_port == plugin._manager.address[1]
    (64, True)
    """
    self.__uvicorn_server_started = False
    # Register all endpoint methods.
    self._init_endpoints()
    
  

    # FIXME: move to setup_manager method
    # A key of this start alone: 32 random bytes as hex text (bytes, as the manager and the template need).
    # It was the constant b'abc' on every node.
    self.manager_auth = os.urandom(32).hex().encode()
    self._manager = get_server_manager(self.manager_auth)
    self._server_queue = self._manager.get_server_queue()
    self._client_queue = self._manager.get_client_queue()
    self.postponed_requests = self.deque()
    self._incoming_requests = self.deque()
    self._incoming_lock = threading.Lock()
    self._stop_request_monitor = threading.Event()
    self._request_monitor_thread = None
    self._request_monitor_last_restart_ts = 0.0
    self._request_monitor_backoff_s = 0.0
    self._request_monitor_restart_failures = 0
    self._last_incoming_drop_log_ts = 0.0
    self._expired_requests_since_log = 0
    self._last_expired_log_ts = 0.0
    self._current_request_client_ip = None

    self._profile_stats = {}
    self._profile_last_log_ts = self.time()

    self.P("manager address: {}".format(self._manager.address))
    _, self.manager_port = self._manager.address

    # Start the FastAPI app
    self.P('Starting FastAPI app...')
    super(FastApiWebAppPlugin, self).on_init()
    self._start_request_monitor_thread()
    return

  def get_deques_stats_str(self):
    with self._incoming_lock:
      incoming_len = len(self._incoming_requests)
    postponed_len = len(self.postponed_requests)
    server_queue_len = self._server_queue.qsize()
    return f"s:{server_queue_len} i:{incoming_len} p:{postponed_len}"

  def on_request(self, request):
    """
    Hook called when a new request arrives from the FastAPI side on the server_queue.

    Parameters
    ----------
    request : dict
      Object containing the following keys:
      - id: str - ID of the request
      - value: tuple - Method name and args for the endpoint handler
      - profile: dict or None - Profiling object
      - t_put_wall_ns: int or None - Wall-clock time when the request was enqueued
      - client_ip: str or None - Address of the HTTP client
    """
    return

  def on_request_monitor_tick(self):
    """
    Hook called on the request monitor thread at each turn of its loop; it does nothing here.

    The monitor calls it before each read of the server queue: about every 0.25 s while no request comes (the
    read's timeout) and right after each request was queued or refused. A web app overrides it for short work
    that must not wait for the plugin thread, which an endpoint that hangs can hold: for example a write to the
    chain store with ``wait=False``.

    Returns
    -------
    None

    Notes
    -----
    An exception raised here is logged in red and the monitor goes on admitting requests, as for ``on_request``.
    The work must stay short: requests wait at the door while it runs. A chain-store write with ``wait=False``
    waits neither for confirmations nor for the plugin thread, and at most 1 ms for the chain store's
    persistence lock, which other threads hold for whole-store walks (a namespace sync's merge holds it for its
    whole answer, about 5 s for 1,000 signed records a replica lacks at 0.35 core): held longer, the write
    stores nothing and ends ``not_ready``, and the caller writes again later.

    Examples
    --------
    >>> self.on_request_monitor_tick()   # the base web app: nothing happens
    """
    return

  def get_request_client_ip(self):
    """
    Address of the HTTP client whose request is being handled.

    Uvicorn resolves it from X-Forwarded-For only for connections from trusted
    proxies (by default 127.0.0.1, where the tunnel agents connect from), so behind
    a tunnel it is the caller's public address and otherwise the TCP peer.

    Returns
    -------
    str or None
      The address while an endpoint or its postponed continuation runs, else None.
    """
    return self._current_request_client_ip

  def on_response(self, method: str, response: dict):
    """
    Hook method called before putting the response on the client_queue.

    Parameters
    ----------
    method : str
      Name of the HTTP method
    response : dict
      Object containing the following keys:
      - id: str - ID of the request
      - value: Any - Actual result of the endpoint handler
    """
    return

  def _start_request_monitor_thread(self):
    """
    Start the request monitor thread unless one is already running.

    The monitor moves requests from the uvicorn side (``_server_queue``) into the plugin's incoming
    queue, where the plugin loop runs their endpoints. It is also the door of that queue: a request
    is refused at once with a 503 (busy, retryable) when the queue is full or when its oldest entry has
    already waited past the queue-wait limit, and every request it queues wakes a plugin loop that is
    waiting idle. The door judges by the age of that oldest entry, not by the expected wait of the new
    request.

    Returns
    -------
    None

    Notes
    -----
    The thread is a daemon named ``FastApiWebAppRequestMonitor``; calling this while it is alive does
    nothing. It runs until ``_stop_request_monitor`` is set or an unexpected error ends it, in which case
    ``_process`` starts it again with a backoff, up to ``MAX_REQUEST_MONITOR_RESTART_RETRIES`` times.
    """
    if self._request_monitor_thread is not None and self._request_monitor_thread.is_alive():
      return

    def _monitor():
      """
      Request monitor loop: admit each server request to the incoming queue or refuse it at once.

      Before each read it runs the ``on_request_monitor_tick`` hook (an exception there is logged in red
      and the loop goes on). For each request read from ``_server_queue`` (a blocking read with a 0.25 s
      timeout, so the stop flag is re-checked while no request comes) it runs the ``on_request`` hook (not for timing
      reports) and warns when the hook outlasts ``REQUEST_TIMEOUT``. It then queues the request and wakes
      the plugin loop, or refuses it with a 503 when the queue already holds ``MAX_INCOMING_REQUESTS`` or
      its oldest entry (a request or a timing report) has already waited longer than the queue-wait limit
      (``MAX_QUEUE_WAIT``, capped by ``REQUEST_TIMEOUT``). Refusing at the door answers the caller at once
      instead of after a long wait in a lagging queue.

      Returns
      -------
      None

      Notes
      -----
      Refusing by the age of the queue head needs no state: it refuses only while the head has already
      waited past the limit, and it stops as soon as the head is within the limit again. It judges by the
      age of the head, not by the expected wait of the new request: after a stall the plugin loop takes at
      most ``MAX_INCOMING_PER_LOOP`` queued entries per lap, expired ones included, so while the expired
      entries drain, new requests that would still have been served in time are refused too. A burst or a
      short stall that has not expired yet is still queued, up to ``MAX_INCOMING_REQUESTS``. A refused
      timing report gets no answer, as nobody waits for one. An unexpected error outside the per-request
      handling is logged and ends the thread.
      """
      try:
        while not self._stop_request_monitor.is_set():
          try:
            # The web app's own work on this thread, before each read: about every 0.25 s while idle and after each
            # request; before, nothing ran here between requests.
            self.on_request_monitor_tick()
          except Exception:
            self.P(f"Exception in on_request_monitor_tick:\n{self.get_exception()}", color='r')
          try:
            request = self._server_queue.get(True, 0.25)
          except queue.Empty:
            continue
          except Exception as exc:
            self.P(f"Request monitor error: {exc}", color='r')
            continue
          # Reset for each request before the try: the refusal below skips timing reports, and if inspecting
          # this request raises, the flag must be neither missing nor left over from the previous request.
          is_profile_event = False
          try:
            value = request.get('value')
            is_profile_event = (
              isinstance(value, (list, tuple)) and len(value) > 0 and value[0] == "__profile__"
            )
            if not is_profile_event:
              t_start = time.perf_counter()
              self.on_request(request)
              timeout_s = self.get_request_timeout()
              if isinstance(timeout_s, (int, float)) and timeout_s > 0:
                elapsed = time.perf_counter() - t_start
                if elapsed > timeout_s:
                  self.P(
                    f"on_request exceeded timeout: {elapsed:.3f}s > {timeout_s:.3f}s",
                    color='y'
                  )
          except Exception:
            self.P(f"Exception in on_request:\n{self.get_exception()}", color='r')
          # The same limit the plugin loop uses to expire queued requests: MAX_QUEUE_WAIT capped by
          # REQUEST_TIMEOUT, or REQUEST_TIMEOUT alone when MAX_QUEUE_WAIT is unset; None when neither is set,
          # which turns the age check below off.
          max_wait = self.get_max_queue_wait()
          with self._incoming_lock:
            # Queue length under the lock: used by the size check and reported in the refusal log.
            queued = len(self._incoming_requests)
            # Enqueue time of the oldest queued entry, a request or a timing report (both carry one). The door
            # judges by the age of this entry, not by the expected wait of the new request: after a stall the
            # loop takes at most MAX_INCOMING_PER_LOOP queued entries per lap, expired ones included, so while
            # the expired ones drain, new requests that would still have been served in time are refused too.
            head_put = self._incoming_requests[0].get('t_put_wall_ns') if queued else None
            # Age of the queue head in seconds; 0 for an empty queue or a head without an integer enqueue time
            # (the uvicorn side always sends one), so such a head never triggers the age refusal.
            head_wait = (time.time_ns() - head_put) / 1e9 if isinstance(head_put, int) else 0.0
            # Refuse when the queue is at its MAX_INCOMING_REQUESTS cap or its head has expired. The age is
            # read fresh for each request, so the door reopens as soon as the head is within the limit again.
            queue_full = queued >= self.get_max_incoming_requests() or (
              max_wait is not None and head_wait > max_wait
            )
            if not queue_full:
              self._incoming_requests.append(request)
              # Wake the plugin loop if it is in an IDLE_LOOP_WAIT, so the request runs on the next lap
              # instead of after the wait; set only after the request is queued, so that lap sees it.
              self._loop_wakeup.set()
          # A refused timing report gets no answer: nobody waits for one.
          if queue_full and not is_profile_event:
            now = time.time()
            if now - self._last_incoming_drop_log_ts >= INCOMING_DROP_LOG_INTERVAL_S:
              self._last_incoming_drop_log_ts = now
              self.P(
                f"Refusing incoming requests: {queued} queued, the oldest for {head_wait:.0f}s.",
                color='y'
              )
            # Answer at once instead of leaving the HTTP side waiting for REQUEST_TIMEOUT. One text names both
            # causes, so a refusal by age does not claim that the queue is full.
            self._reply_unhandled_request(
              request, 503, "Server busy: request queue is full or its oldest entry has waited past the limit."
            )
      except Exception:
        self.P(f"Request monitor crashed:\n{self.get_exception()}", color='r')
        return

    self._request_monitor_thread = threading.Thread(
      target=_monitor,
      name="FastApiWebAppRequestMonitor",
      daemon=True
    )
    self._request_monitor_thread.start()
    return

  def create_postponed_request(self, solver_method, method_kwargs={}):
    """
    Create a postponed request to be processed by the plugin in the next loop.
    Parameters
    ----------
    solver_method : method
        The method that will solve the postponed request.
    method_kwargs : dict
        The keyword arguments to be passed to the solver_method.
    Returns
    -------
    res : PostponedRequest
        The postponed request object.
    """
    return PostponedRequest(
      solver_method=solver_method,
      method_kwargs=method_kwargs
    )

  def get_postponed_dict(self, request_id, request_value, endpoint_name):
    return {
      'id': request_id,
      'value': request_value,
      'endpoint_name': endpoint_name,
      'profile': None,
      'client_ip': None,
    }

  def parse_postponed_dict(self, request):
    return request['id'], request['value'], request['endpoint_name'], request.get('profile')

  def get_additional_fastapi_data(self):
    """
    Get additional data to be included in the FastAPI response.

    Returns
    -------
    dict - additional data to be included in the FastAPI response.
    """
    additional_env_vars = self.get_additional_env_vars()
    additional_env_vars = {
      (k.lower() if isinstance(k, str) else k): v for k, v in additional_env_vars.items()
    }
    return {
      # TO BE REMOVED maybe (they are also in the additional_data, but maybe the client expects these keys)
      'server_node_addr': self.e2_addr,
      'evm_network' : self.evm_network,
      **additional_env_vars
    }

  def __fastapi_process_response(self, response):
    if self.cfg_response_format == 'RAW':
      return response
    fastapi_additional = self.get_additional_fastapi_data()
    envelope = {
      'result': response,
      **fastapi_additional
    }
    if isinstance(response, dict):
      status_code = response.get('status_code')
      if status_code is not None:
        envelope['status_code'] = status_code
    return envelope

  def _reply_unhandled_request(self, request, status_code, error):
    """Answer a request without running its endpoint."""
    response = {
      'id': request.get('id'),
      'value': self.__fastapi_process_response({
        'error': error,
        'status_code': status_code,
        'logged': True,
      }),
    }
    if isinstance(request.get('profile'), dict):
      response['profile'] = request['profile']
    self._client_queue.put(response)
    return

  def _reject_expired_request(self, request, method):
    """
    Answer with a 503, without running the endpoint, a request that waited in the
    incoming queue longer than `MAX_QUEUE_WAIT`. Under overload this keeps the
    plugin loop on requests whose callers are still waiting.

    Returns
    -------
    bool
      True if the request expired and was answered.
    """
    max_wait = self.get_max_queue_wait()
    t_put_wall_ns = request.get('t_put_wall_ns')
    if max_wait is None or not isinstance(t_put_wall_ns, int):
      return False
    waited = (time.time_ns() - t_put_wall_ns) / 1e9
    if waited <= max_wait:
      return False
    self._expired_requests_since_log += 1
    now = time.time()
    if now - self._last_expired_log_ts >= INCOMING_DROP_LOG_INTERVAL_S:
      self.P(
        f"Dropped {self._expired_requests_since_log} request(s) that waited more than "
        f"{max_wait:.0f}s in the queue (last: {method} after {waited:.0f}s).[{self.get_deques_stats_str()}]",
        color='y'
      )
      self._last_expired_log_ts = now
      self._expired_requests_since_log = 0
    self._reply_unhandled_request(
      request, 503, f"Server busy: request waited {waited:.0f}s in the queue."
    )
    return True

  def __fastapi_handle_response(self, id, value, profile, method):
    # TODO: add here message signing
    if self.cfg_log_requests:
      self.P(f"Request {id} for {method} processed.[{self.get_deques_stats_str()}]")
    response = {
      'id': id,
      'value': self.__fastapi_process_response(value)
    }
    if isinstance(profile, dict):
      response['profile'] = profile
    self.on_response(method, response)
    self._client_queue.put(response)
    return

  def _is_private_inference(self):
    """Determine whether to redact inference exceptions on this instance.

    The default preserves the legacy private instance. Inference plugins can
    override the hook to read their effective local configuration.

    Parameters
    ----------
    None

    Returns
    -------
    bool
      True when the instance requires private inference exceptions.

    Examples
    --------
    >>> private = plugin._is_private_inference()  # doctest: +SKIP
    """
    return self.get_instance_id() == 'phishops-email-drafts'

  def _should_redact_inference_exception(self):
    """Permit detailed diagnostics only when the policy explicitly allows them.

    Treat a broken policy as private so its exception cannot expose details
    from the request failure currently being handled.

    Parameters
    ----------
    None

    Returns
    -------
    bool
      True when request exception details must be redacted.

    Examples
    --------
    >>> redact = plugin._should_redact_inference_exception()  # doctest: +SKIP
    """
    try:
      # Use identity so a malformed value cannot opt out via truthiness.
      return self._is_private_inference() is not False
    except Exception:
      return True

  def _process_postponed_request(self, request):
    """
    Run the solver of one postponed request, on the plugin thread, and queue its answer or keep it postponed.

    Parameters
    ----------
    request : dict
      The postponed request's record (``get_postponed_dict``): ``id``, ``value`` (the ``PostponedRequest``),
      ``endpoint_name``, ``profile`` and ``client_ip``.

    Returns
    -------
    dict or None
      The record of the request when the solver postponed it again; None when it was answered.

    Notes
    -----
    A solver that raises is answered with an error (status 500). Ordinary instances retain the established red
    diagnostic line with endpoint, solver, keyword-argument names and traceback. Private instances log a fixed
    message and return a fixed error.

    Examples
    --------
    >>> self._process_postponed_request(self.get_postponed_dict("r1", PostponedRequest(solve, {"x": 1}), "work"))
    """
    id, value, endpoint_name, profile = self.parse_postponed_dict(request)

    method = value.get_solver_method()
    kwargs = value.get_method_kwargs()
    client_ip = request.get('client_ip')

    try:
      self._current_request_client_ip = client_ip
      if isinstance(profile, dict):
        self._profile_slice_start(profile, endpoint_name, t_put_wall_ns=None)
      value = method(**kwargs)
      if isinstance(profile, dict):
        self._profile_slice_end(profile)
    except Exception as exc:
      if self._should_redact_inference_exception():
        # A solver can raise with private data in its error text or exception type.
        self.P('Exception occurred while processing a postponed private inference request.', color='r')
        error = 'Internal server error.'
      else:
        # Preserve the established diagnostic detail for every other web app.
        error_log = (
          f'Exception occurred while processing postponed request for {endpoint_name} '
          f'with method {method.__name__} and args:\n{list(kwargs)}\n'
          f'Exception:\n{self.get_exception()}'
        )
        self.P(error_log, color='r')
        error = str(exc)
      value = {
        'error': error,
        'status_code': 500,
        'logged': True,
      }
      if isinstance(profile, dict):
        self._profile_slice_end(profile)
    finally:
      self._current_request_client_ip = None

    if isinstance(value, PostponedRequest):
      postponed = self.get_postponed_dict(
        request_id=id,
        request_value=value,
        endpoint_name=endpoint_name
      )
      postponed['profile'] = profile
      postponed['client_ip'] = client_ip
      return postponed

    self.__fastapi_handle_response(
      id=id,
      value=value,
      profile=profile,
      method=method,
    )
    return None

  def _process_incoming_request(self, request):
    """
    Run the endpoint one incoming request names, on the plugin thread, and queue its answer.

    A timing report from the server side is handled apart, and a request that waited past the queue-wait limit is
    answered with a 503 without running. Otherwise the endpoint runs with the request's arguments (a trailing dict
    as its keyword arguments when it takes ``**kwargs``): a ``PostponedRequest`` it returns is kept for later
    laps, any other value is the answer.

    Parameters
    ----------
    request : dict
      The request the monitor queued: ``id``, ``value`` (the endpoint's name, then its arguments), ``profile``,
      ``t_put_wall_ns`` and ``client_ip``.

    Returns
    -------
    dict or None
      The postponed request's record when the endpoint postponed it; None when it was answered or refused.

    Notes
    -----
    An endpoint that raises, or one that is not registered, is answered with an error (status 500, 404 for an
    unknown endpoint). Ordinary instances retain the established red diagnostic line with endpoint, argument
    names and traceback. Private instances log a fixed message and return a fixed error.

    Examples
    --------
    >>> self._process_incoming_request({"id": "r1", "value": ("add_secrets", payload), "profile": None})
    """
    id = request.get('id')
    value = request.get('value')
    profile = request.get('profile')
    t_put_wall_ns = request.get('t_put_wall_ns')
    client_ip = request.get('client_ip')

    if isinstance(value, (list, tuple)) and len(value) > 0 and value[0] == "__profile__":
      try:
        self._handle_profile_event(value[1])
      except Exception:
        self.P(f"Failed handling profile event:\n{self.get_exception()}", color='r')
      return None

    method = value[0]
    args = value[1:]

    if self._reject_expired_request(request, method):
      return None

    # The endpoint the request names (None when it is not registered), looked up before the try so the error line
    # below can name its arguments; and the call's keyword arguments, none until a trailing dict is taken below.
    endpoint, kwargs = self._endpoints.get(method), {}
    try:
      if self.cfg_log_requests:
        self.P(f"Received request {id} for {method}.[{self.get_deques_stats_str()}]")
      if endpoint is None:
        raise ValueError(f"Endpoint '{method}' not found in registered endpoints.")
      has_kwargs = any(
        param.kind is inspect.Parameter.VAR_KEYWORD
        for param in inspect.signature(endpoint).parameters.values()
      )
      if has_kwargs and args and isinstance(args[-1], dict):
        kwargs = args[-1]
        args = args[:-1]
      else:
        kwargs = {}
      if isinstance(profile, dict):
        self._profile_slice_start(profile, method, t_put_wall_ns=t_put_wall_ns)
      self._current_request_client_ip = client_ip
      value = endpoint(*args, **kwargs)
      if isinstance(profile, dict):
        self._profile_slice_end(profile)
    except Exception as exc:
      if self._should_redact_inference_exception():
        self.P('Exception occurred while processing a private inference request.', color='r')
        # Only a missing registered route is a private 404.
        status_code = 404 if endpoint is None else 500
        error = 'Not found.' if endpoint is None else 'Internal server error.'
      else:
        # Preserve the established diagnostic detail for every other web app.
        names = ([] if endpoint is None else list(inspect.signature(endpoint).parameters)[:len(args)]) + list(kwargs)
        error_log = (
          "Exception occured while processing\n"
          "Request: {}\nArgs: {}\nException:\n{}".format(
            method, names, self.get_exception()
          )
        )
        self.P(error_log, color='r')
        # Preserve the established status mapping and response text for ordinary web apps.
        status_code = 404 if isinstance(exc, ValueError) and "not found" in str(exc) else 500
        error = str(exc)
      value = {
        'error': error,
        'status_code': status_code,
        'logged': True,
      }
      if isinstance(profile, dict):
        self._profile_slice_end(profile)
    finally:
      self._current_request_client_ip = None

    if isinstance(value, PostponedRequest):
      self.P(f"Postponing request {id} for {method}.")
      postponed = self.get_postponed_dict(
        request_id=id,
        request_value=value,
        endpoint_name=method
      )
      postponed['profile'] = profile
      postponed['client_ip'] = client_ip
      return postponed

    self.__fastapi_handle_response(
      id=id,
      value=value,
      profile=profile,
      method=method
    )
    return None

  def _process(self):
    if not self._stop_request_monitor.is_set():
      if self._request_monitor_thread is None or not self._request_monitor_thread.is_alive():
        now = self.time()
        if self._request_monitor_backoff_s <= 0:
          self._request_monitor_backoff_s = REQUEST_MONITOR_RESTART_MIN_BACKOFF_S
        next_allowed = self._request_monitor_last_restart_ts + self._request_monitor_backoff_s
        if now >= next_allowed:
          max_retries = self.get_max_request_monitor_restart_retries()
          if self._request_monitor_restart_failures >= max_retries:
            msg = (
              "Request monitor thread failed to start after "
              f"{self._request_monitor_restart_failures} retries."
            )
            self.P(msg, color='r')
            raise RuntimeError(msg)
          self.P("Request monitor thread not running; restarting.", color='y')
          self._start_request_monitor_thread()
          self._request_monitor_last_restart_ts = now
          self._request_monitor_backoff_s = min(
            REQUEST_MONITOR_RESTART_MAX_BACKOFF_S,
            self._request_monitor_backoff_s * 2
          )
          self._request_monitor_restart_failures += 1
      else:
        self._request_monitor_backoff_s = 0.0
        self._request_monitor_restart_failures = 0
      # endif request monitor needs (re)starting
    # endif request monitor is not stopped

    new_postponed_requests = []
    process_budget_s = self.get_process_budget_s()
    deadline = None
    if isinstance(process_budget_s, (int, float)):
      deadline = time.perf_counter() + process_budget_s

    max_incoming = self.get_max_incoming_per_loop()
    max_postponed = self.get_max_postponed_per_loop()
    remaining_incoming = max_incoming
    remaining_postponed = max_postponed

    def _budget_exceeded():
      if deadline is None:
        return False
      return time.perf_counter() >= deadline

    def _can_take(remaining):
      return remaining is None or remaining > 0

    def _mark_incoming():
      nonlocal remaining_incoming
      if remaining_incoming is not None:
        remaining_incoming -= 1

    def _mark_postponed():
      nonlocal remaining_postponed
      if remaining_postponed is not None:
        remaining_postponed -= 1

    def _popleft_incoming():
      with self._incoming_lock:
        if not self._incoming_requests:
          return None
        return self._incoming_requests.popleft()

    def _popleft_postponed():
      if not self.postponed_requests:
        return None
      return self.postponed_requests.popleft()

    def _try_postponed():
      nonlocal remaining_postponed
      if not _can_take(remaining_postponed):
        return False
      request = _popleft_postponed()
      if request is None:
        return False
      postponed = self._process_postponed_request(request)
      if postponed is not None:
        new_postponed_requests.append(postponed)
      _mark_postponed()
      return True

    def _try_incoming():
      nonlocal remaining_incoming
      if not _can_take(remaining_incoming):
        return False
      request = _popleft_incoming()
      if request is None:
        return False
      postponed = self._process_incoming_request(request)
      if postponed is not None:
        self.postponed_requests.append(postponed)
      _mark_incoming()
      return True

    if self.cfg_fair_scheduling:
      next_is_postponed = True
      while True:
        if _budget_exceeded():
          break
        if (not _can_take(remaining_postponed)) and (
          not _can_take(remaining_incoming)
        ):
          break

        if next_is_postponed:
          processed = _try_postponed() or _try_incoming()
        else:
          processed = _try_incoming() or _try_postponed()

        if not processed:
          break
        next_is_postponed = not next_is_postponed
    else:
      while True:
        if _budget_exceeded() or (not _can_take(remaining_postponed)):
          break
        request = _popleft_postponed()
        if request is None:
          break
        postponed = self._process_postponed_request(request)
        if postponed is not None:
          new_postponed_requests.append(postponed)
        _mark_postponed()

      while True:
        if _budget_exceeded() or (not _can_take(remaining_incoming)):
          break
        request = _popleft_incoming()
        if request is None:
          break
        postponed = self._process_incoming_request(request)
        if postponed is not None:
          self.postponed_requests.append(postponed)
        _mark_incoming()
    # endif fair scheduling

    for request in new_postponed_requests:
      self.postponed_requests.append(request)

    self._maybe_log_profile_stats()
    super(FastApiWebAppPlugin, self)._process()
    return None

  def _profile_slice_start(self, profile, endpoint_name, t_put_wall_ns=None):
    profile.setdefault('endpoint', endpoint_name)
    if isinstance(t_put_wall_ns, int):
      profile.setdefault('t_put_wall_ns', t_put_wall_ns)
      profile['t_plugin_dequeue_wall_ns'] = time.time_ns()

    profile.setdefault('slice_count', 0)
    profile.setdefault('exec_total_ns', 0)
    t_slice_start = time.perf_counter_ns()
    profile.setdefault('t_endpoint_start_ns', t_slice_start)
    profile['t_slice_start_ns'] = t_slice_start
    return

  def _profile_slice_end(self, profile):
    slice_end = time.perf_counter_ns()
    profile['t_endpoint_end_ns'] = slice_end
    slice_start = profile.get('t_slice_start_ns')
    if isinstance(slice_start, int) and slice_end >= slice_start:
      profile['t_slice_end_ns'] = slice_end
      profile['slice_count'] = int(profile.get('slice_count', 0)) + 1
      profile['exec_total_ns'] = int(profile.get('exec_total_ns', 0)) + (slice_end - slice_start)
    return

  def _handle_profile_event(self, profile):
    if not isinstance(profile, dict):
      return
    if self.cfg_profile_rate <= 0:
      return

    endpoint = profile.get('endpoint') or 'unknown'
    def _delta_ms(a, b):
      if isinstance(a, int) and isinstance(b, int) and b >= a:
        return (b - a) / 1e6
      return None

    total_ms = _delta_ms(profile.get('t_http_start_ns'), profile.get('t_before_return_ns'))
    wait_ms = _delta_ms(profile.get('t_wait_start_ns'), profile.get('t_wait_end_ns'))
    queue_ms = _delta_ms(profile.get('t_put_wall_ns'), profile.get('t_plugin_dequeue_wall_ns'))
    exec_ms = None
    if isinstance(profile.get('exec_total_ns'), int):
      exec_ms = profile['exec_total_ns'] / 1e6

    def _from_start(target):
      start = profile.get('t_http_start_ns')
      if isinstance(start, int) and isinstance(target, int) and target >= start:
        return (target - start) / 1e6
      return None

    endpoint_start = profile.get('t_endpoint_start_ns')
    endpoint_end = profile.get('t_endpoint_end_ns') or profile.get('t_slice_end_ns')

    detailed = {
      'until_call_plugin_start': _from_start(profile.get('t_before_call_plugin_ns')),
      'until_put_start': _from_start(profile.get('t_put_start_ns')),
      'until_put_end': _from_start(profile.get('t_put_end_ns')),
      'until_wait_start': _from_start(profile.get('t_wait_start_ns')),
      'until_endpoint_start': _from_start(endpoint_start),
      # Here we use the slice end since the value should be from the last slice
      'until_endpoint_end': _from_start(endpoint_end),
      'until_wait_end': _from_start(profile.get('t_wait_end_ns')),
      'until_call_plugin_end': _from_start(profile.get('t_after_call_plugin_ns')),
      'until_return': _from_start(profile.get('t_before_return_ns')),
    }

    stats = self._profile_stats.get(endpoint)
    if stats is None:
      stats = {
        'n': 0,
        # short section
        'sum_total_ms': 0.0,
        'sum_wait_ms': 0.0,
        'sum_queue_ms': 0.0,
        'sum_exec_ms': 0.0,
        'max_total_ms': 0.0,
        # detailed section
        'sum_until_call_plugin_start': 0.0,
        'sum_until_put_start': 0.0,
        'sum_until_put_end': 0.0,
        'sum_until_wait_start': 0.0,
        'sum_until_endpoint_start': 0.0,
        'sum_until_endpoint_end': 0.0,
        'sum_until_wait_end': 0.0,
        'sum_until_call_plugin_end': 0.0,
        'sum_until_return': 0.0
      }
      self._profile_stats[endpoint] = stats

    stats['n'] += 1
    if total_ms is not None:
      stats['sum_total_ms'] += total_ms
      if total_ms > stats['max_total_ms']:
        stats['max_total_ms'] = total_ms
    if wait_ms is not None:
      stats['sum_wait_ms'] += wait_ms
    if queue_ms is not None:
      stats['sum_queue_ms'] += queue_ms
    if exec_ms is not None:
      stats['sum_exec_ms'] += exec_ms
    for key, val in detailed.items():
      sum_key = f"sum_{key}"
      if val is not None and sum_key in stats:
        stats[sum_key] += val

    self._maybe_log_debug_timings(
      endpoint=endpoint,
      stats=stats,
      total_ms=total_ms,
      wait_ms=wait_ms,
      queue_ms=queue_ms,
      exec_ms=exec_ms,
      detailed=detailed,
      slice_count=profile.get('slice_count'),
    )
    return

  def _maybe_log_debug_timings(self, endpoint, stats, total_ms, wait_ms, queue_ms, exec_ms, detailed, slice_count):
    if not self.cfg_profile_log_per_request:
      return
    if not self.cfg_debug_timings:
      return

    batch = stats.get('debug_timings_batch')
    if batch is None:
      batch = {
        't': [],
        'w': [],
        'q': [],
        'e': [],
        'steps': [],
        'call_start': [],
        'put_s': [],
        'put_e': [],
        'wait_s': [],
        'ep_s': [],
        'ep_e': [],
        'wait_e': [],
        'call_e': [],
        'ret': [],
      }
      stats['debug_timings_batch'] = batch

    batch['t'].append(float(total_ms or 0.0))
    batch['w'].append(float(wait_ms or 0.0))
    batch['q'].append(float(queue_ms or 0.0))
    batch['e'].append(float(exec_ms or 0.0))
    batch['steps'].append(int(slice_count or 0))
    batch['call_start'].append(float(detailed.get('until_call_plugin_start') or 0.0))
    batch['put_s'].append(float(detailed.get('until_put_start') or 0.0))
    batch['put_e'].append(float(detailed.get('until_put_end') or 0.0))
    batch['wait_s'].append(float(detailed.get('until_wait_start') or 0.0))
    batch['ep_s'].append(float(detailed.get('until_endpoint_start') or 0.0))
    batch['ep_e'].append(float(detailed.get('until_endpoint_end') or 0.0))
    batch['wait_e'].append(float(detailed.get('until_wait_end') or 0.0))
    batch['call_e'].append(float(detailed.get('until_call_plugin_end') or 0.0))
    batch['ret'].append(float(detailed.get('until_return') or 0.0))

    if len(batch['t']) < self.get_debug_timings_steps():
      return

    base = (
      f"<{endpoint}> timings(ms): "
      f"t {self._format_debug_timing_list(batch['t'])} | "
      f"w {self._format_debug_timing_list(batch['w'])} | "
      f"q {self._format_debug_timing_list(batch['q'])} | "
      f"e {self._format_debug_timing_list(batch['e'])} | "
      f"steps {self._format_debug_steps_list(batch['steps'])}"
    )
    if self.cfg_profile_log_detailed:
      detail = (
        f" | detail call_start={self._format_debug_timing_list(batch['call_start'])} "
        f"put_s={self._format_debug_timing_list(batch['put_s'])} put_e={self._format_debug_timing_list(batch['put_e'])} "
        f"wait_s={self._format_debug_timing_list(batch['wait_s'])} ep_s={self._format_debug_timing_list(batch['ep_s'])} "
        f"ep_e={self._format_debug_timing_list(batch['ep_e'])} wait_e={self._format_debug_timing_list(batch['wait_e'])} "
        f"call_e={self._format_debug_timing_list(batch['call_e'])} ret={self._format_debug_timing_list(batch['ret'])}"
      )
      self.P(base + detail)
    else:
      self.P(base)

    for values in batch.values():
      values.clear()
    return

  def _format_debug_timing_list(self, values):
    return "[" + ", ".join(f"{float(value):.2f}" for value in values) + "]"

  def _format_debug_steps_list(self, values):
    return "[" + ", ".join(str(int(value)) for value in values) + "]"

  def _maybe_log_profile_stats(self):
    if self.cfg_profile_rate <= 0:
      return
    interval = self.cfg_profile_log_interval
    if not isinstance(interval, (int, float)) or interval <= 0:
      return
    now = self.time()
    if now - self._profile_last_log_ts < interval:
      return
    self._profile_last_log_ts = now

    if not self._profile_stats:
      return

    parts = []
    for endpoint, stats in sorted(self._profile_stats.items()):
      n = max(int(stats.get('n', 0)), 1)
      avg_total = stats['sum_total_ms'] / n
      avg_wait = stats['sum_wait_ms'] / n
      avg_queue = stats['sum_queue_ms'] / n
      avg_exec = stats['sum_exec_ms'] / n
      max_total = stats.get('max_total_ms', 0.0)
      parts.append(f"{endpoint}: n {n} | t {avg_total:.2f} | w {avg_wait:.2f} | q {avg_queue:.2f} | e {avg_exec:.2f} | max_t {max_total:.2f}")
      if self.cfg_profile_log_detailed:
        def _avg(name):
          return stats.get(name, 0.0) / n
        parts.append(
          f"  detail: call_start={_avg('sum_until_call_plugin_start'):.2f} "
          f"put_s={_avg('sum_until_put_start'):.2f} put_e={_avg('sum_until_put_end'):.2f} "
          f"wait_s={_avg('sum_until_wait_start'):.2f} ep_s={_avg('sum_until_endpoint_start'):.2f} "
          f"ep_e={_avg('sum_until_endpoint_end'):.2f} wait_e={_avg('sum_until_wait_end'):.2f} "
          f"call_e={_avg('sum_until_call_plugin_end'):.2f} ret={_avg('sum_until_return'):.2f}"
        )
    self.P("FastAPI timings:\n" + "\n".join(parts))
    return

  def on_close(self):
    self._stop_request_monitor.set()
    if self._request_monitor_thread is not None:
      self._request_monitor_thread.join(timeout=1.0)
    self._manager.shutdown()
    super(FastApiWebAppPlugin, self).on_close()
    return

  def __get_uvicorn_process_args(self):
    return f"uvicorn --app-dir {self.script_temp_dir} main:app --host 0.0.0.0 --port {self.port}"

  def get_default_description(self):
    return self.__doc__
  
  
  def on_log_handler(self, text, key=None):
    super(FastApiWebAppPlugin, self).on_log_handler(text)
    STARTUP_MSG = "Uvicorn running on "
    if STARTUP_MSG in text:
      self.__uvicorn_server_started = True
      match = self.re.search(r"running on (.*?) \(Press", text)
      found = match.group(1) if match else ""
      self.P(f"Server {self.api_title} started on {found}", boxed=True)
    return

  def _setup_api_identifier_semaphore_env(self):
    """
    Export the optional logical API identifier for semaphore consumers.

    Paired container apps use this value to route requests by a stable public
    identifier instead of deriving an identifier from generated semaphore keys.
    """
    api_identifier = self.cfg_api_identifier
    if api_identifier is None:
      return
    api_identifier = str(api_identifier).strip()
    if not api_identifier or api_identifier.lower() in ["none", "null"]:
      return
    self.semaphore_set_env('API_IDENTIFIER', api_identifier)
    return


  def _setup_semaphore_env(self):
    """
    Expose the runtime FastAPI endpoint via semaphore for paired plugins.

    Uses the allocated runtime port (`self.port`), not the configured fallback
    (`self.cfg_port`), because web-app plugins may be rebound dynamically.
    """
    localhost_ip = None
    try:
      localhost_ip = self.log.get_localhost_ip()
    except Exception as ex:
      self.P("Failed to resolve localhost IP for API semaphore export: {}".format(ex), color='y')

    port = self.port
    if isinstance(localhost_ip, str) and localhost_ip.strip():
      self.semaphore_set_env('API_IP', localhost_ip)
    else:
      self.P("Skipping API_IP semaphore export: localhost IP unavailable", color='y')

    if port:
      self.semaphore_set_env('API_PORT', str(port))
      if isinstance(localhost_ip, str) and localhost_ip.strip():
        self.semaphore_set_env('API_URL', 'http://{}:{}'.format(localhost_ip, port))
      else:
        self.P("Skipping API_URL semaphore export: localhost IP unavailable", color='y')
    self._setup_api_identifier_semaphore_env()
    return

  @property
  def jinja_args(self):
    cfg_jinja_args = self.deepcopy(self.cfg_jinja_args)

    dct_pages = cfg_jinja_args.pop('html_files', self.cfg_pages)
    for page in dct_pages:
      page['method'] = 'get'

    static_directory = cfg_jinja_args.pop('static_directory', self.cfg_static_directory)
    default_route = self.cfg_default_route

    return {
      'static_directory': static_directory,
      'html_files': dct_pages,
      'manager_port': self.manager_port,
      'manager_auth': self.manager_auth,
      'api_title': self.api_title,
      'api_summary': repr(self.cfg_api_summary or f"Ratio1 WebApp created with {self.get_signature()} plugin"),
      'api_description': repr(self.cfg_api_description or self.get_default_description()),
      'api_version': repr(self.__version__),
      'node_comm_params': self._node_comms_jinja_args,
      'debug_web_app': self.cfg_debug_web_app,
      'debug_timings': self.cfg_debug_timings,
      'debug_timings_steps': self.get_debug_timings_steps(),
      'default_route': default_route,
      'profile_rate': float(self.cfg_profile_rate or 0.0),
      'profile_log_per_request': bool(self.cfg_profile_log_per_request),
      'request_timeout': self.get_request_timeout(),
      'additional_fastapi_data': self.get_additional_fastapi_data(),
      **cfg_jinja_args,
    }

  def get_start_commands(self):
    super_start_commands = super(FastApiWebAppPlugin, self).get_start_commands()
    return [self.__get_uvicorn_process_args()] + super_start_commands
