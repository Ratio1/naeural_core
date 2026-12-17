"""Hold the node's stock dAuth credentials outside configuration and environment."""

import base64
import json
import os
from threading import Lock

from naeural_core.utils.process_credentials import RetiredCredentialFingerprints
from ratio1.const import COMMS
from ratio1.const.base import dAuth
from ratio1.const.environment import ENVIRONMENT


DAUTH_CREDENTIALS_KEY = "_runtime_dauth_credentials"
_MQTT_SIGNING_KEY = "EE_MQTT_JWT_KEY"
_PRIVATE_KEYS = dAuth.DAUTH_CREDENTIAL_ENV_KEYS | {_MQTT_SIGNING_KEY}  # Capture local provisioning even on an older SDK.
_TUNNEL_PREFIX = "EE_CLOUDFLARE_TOKEN_"
MQTT_PASSWORD_REF = "$EE_MQTT"
GIT_TOKEN_REF = "$EE_GITVER"
_MQTT_IDENTITY_FIELDS = {
  COMMS.HOST: ENVIRONMENT.EE_MQTT_HOST,
  COMMS.USER: ENVIRONMENT.EE_MQTT_USER,
  COMMS.PORT: ENVIRONMENT.EE_MQTT_PORT,
}
_MQTT_ASSIGNMENT_KEYS = {*_MQTT_IDENTITY_FIELDS.values(), ENVIRONMENT.EE_MQTT, ENVIRONMENT.EE_MQTT_HOSTS}
_ASSIGNED_MQTT_DEFAULT_PORT = 8883  # Stock Edge and the SDK use the same TLS port when the issuer omits it.


def _mqtt_port(value):
  """Normalize a supplied MQTT port number.

  Parameters
  ----------
  value : object
    Port from a signed reply or the runtime transport parameters.

  Returns
  -------
  int or None
    Validated port, or None for an invalid port.

  Examples
  --------
  >>> _mqtt_port('8883')
  8883
  """
  if isinstance(value, str):
    digits = value.strip().lstrip('0')  # Accept numeric environment strings while bounding the conversion.
    value = int(digits) if len(digits) <= 5 and digits.isascii() and digits.isdecimal() else None
  return value if type(value) is int and 1 <= value <= 65535 else None  # Booleans are not port numbers.


def _mqtt_assignment(grants):
  """Validate the signed broker profile before replacing any private grants.

  Parameters
  ----------
  grants : dict
    Fields in the authenticated startup reply.

  Returns
  -------
  dict or None
    Immutable-endpoint profile fields, or None for an incomplete or invalid assignment.

  Examples
  --------
  >>> _mqtt_assignment({'EE_MQTT_PORT': 8883}) is None
  True
  """
  if not _MQTT_ASSIGNMENT_KEYS.intersection(grants):
    return {}  # Some verified replies carry only non-MQTT grants, including a revocation clear.
  host, user, password = (grants.get(key) for key in (ENVIRONMENT.EE_MQTT_HOST, ENVIRONMENT.EE_MQTT_USER,
                                                     ENVIRONMENT.EE_MQTT))
  if (not all(isinstance(value, str) and value.strip() and '\0' not in value for value in (host, user, password))
      or any(char.isspace() for char in host)):
    return None  # Never complete an assigned identity with locally configured host, user or password.
  raw_port = grants.get(ENVIRONMENT.EE_MQTT_PORT)
  missing_port = raw_port is None or isinstance(raw_port, str) and not raw_port.strip()
  port = _ASSIGNED_MQTT_DEFAULT_PORT if missing_port else _mqtt_port(raw_port)
  if port is None:
    return None  # An explicit invalid port must not select a different endpoint.
  hosts = grants.get(ENVIRONMENT.EE_MQTT_HOSTS)
  if isinstance(hosts, str):
    try:
      hosts = json.loads(hosts)  # Preserve the accepted legacy JSON representation of a candidate list.
    except ValueError:
      return None
  if hosts is None:
    hosts = ()  # An omitted signed candidate list authorizes no fallback endpoints.
  if (not isinstance(hosts, (list, tuple)) or any(not isinstance(value, str) or not value
      or '\0' in value or any(char.isspace() for char in value) for value in hosts)):
    return None
  secured = {key: grants.get(key) for key in (ENVIRONMENT.EE_SECURED, ENVIRONMENT.EE_MQTT_SECURED)}
  if any(value is not None and str(value).strip().upper() not in ('0', '1', 'FALSE', 'TRUE')
         for value in secured.values()):
    return None  # An unrecognized trust flag must not silently authorize plaintext.
  certificate = grants.get(ENVIRONMENT.EE_MQTT_CERT)
  if certificate is not None and (not isinstance(certificate, str) or '\0' in certificate):
    return None  # A signed CA setting is a path, with an empty value allowed for the normal trust fallback.
  return {
    ENVIRONMENT.EE_MQTT_HOST: host, ENVIRONMENT.EE_MQTT_USER: user, ENVIRONMENT.EE_MQTT_PORT: port,
    ENVIRONMENT.EE_MQTT_HOSTS: tuple(hosts),  # Store the accepted candidate sequence independently of the reply.
    **secured,
  }


def _relay_credentials(grants):
  """Decode the relay username and password from one provisioning snapshot.

  Parameters
  ----------
  grants : dict
    Current or locally provisioned dAuth credentials.

  Returns
  -------
  tuple of str
    Relay account and password, or two empty strings if unavailable.

  Examples
  --------
  >>> _relay_credentials({})
  ('', '')
  """
  relay_key = grants.get("EE_IPFS_API_KEY_BASE64")
  if relay_key:
    try:
      account, separator, secret = base64.b64decode(relay_key, validate=True).decode("utf-8").partition(":")
      if account and separator and secret:
        return account, secret  # A partial or malformed account never reaches the transport.
    except ValueError:
      pass  # The R1FS engine reports unavailable relay authentication without printing the input.
  return "", ""  # Empty arguments keep the SDK from falling back to a later environment copy.


class RuntimeDauthCredentials:
  """Keep a node's local provisioning and latest verified grant snapshot.

  The locally provisioned values enable a seed or offline bootstrap. After the
  first accepted reply, omitted fields are cleared except for the optional local
  updater credential. Configuration retains references to these values.

  Parameters
  ----------
  None

  Returns
  -------
  RuntimeDauthCredentials
    Holder for a single node identity.

  Examples
  --------
  >>> holder = RuntimeDauthCredentials()
  >>> _ = holder.accept({"EE_SUPERVISOR": False})
  >>> holder.get("EE_MQTT") is None
  True
  """

  def __init__(self):
    # Move only the known stock credentials out of the node's inherited environment.
    self.__local = {key: os.environ.pop(key) for key in _PRIVATE_KEYS if key in os.environ}
    if self.__local.get(_MQTT_SIGNING_KEY) == "null":
      self.__local.pop(_MQTT_SIGNING_KEY)  # The missing-key sentinel is not a credential to redact.
    self.__local_mqtt = {key: os.getenv(key) for key in (*_MQTT_IDENTITY_FIELDS.values(), ENVIRONMENT.EE_MQTT_HOSTS)}
    self.__latest = None  # No oracle has replaced local bootstrap inputs yet.
    self.__refresh_lock = Lock()  # A concurrent replacement must retire each preceding generation once.
    self.__retired = RetiredCredentialFingerprints()  # This is consulted only for redaction.

  def __remember_retired(self, previous, current, local_updater):
    """Keep only diagnostic fingerprints of values removed from a grant generation.

    Parameters
    ----------
    previous : dict
      Formerly usable credentials.
    current : dict
      Newly usable credentials.
    local_updater : dict
      Optional local updater configuration that can remain usable.

    Returns
    -------
    None

    Examples
    --------
    >>> # An accepted reply retires a superseded relay credential and its decoded alias.
    """
    retired = set(previous.values()) - set(current.values()) - set(local_updater.values())
    if previous.get("EE_IPFS_API_KEY_BASE64") != current.get("EE_IPFS_API_KEY_BASE64"):
      retired.add(_relay_credentials(previous)[1])  # A launcher alias may contain the decoded password.
    retired.discard("")  # An absent relay value is not a credential.
    if retired:
      self.__retired.remember(retired)  # Publish fingerprints before switching active credentials.

  def accept(self, verified_grants):
    """Replace the node's grant snapshot after an accepted reply.

    An ordinary node cannot retain tunnel grants from an earlier oracle role.

    Parameters
    ----------
    verified_grants : dict
      Grant fields from the authenticated SDK return value.

    Returns
    -------
    dict or None
      Accepted environment settings with a canonical MQTT profile, or None
      when Core should try again with the same node identity.

    Examples
    --------
    >>> RuntimeDauthCredentials().accept({"EE_SUPERVISOR": False})
    {'EE_SUPERVISOR': False}
    """
    supervisor = verified_grants.get("EE_SUPERVISOR") is True  # Stock dAuth signs a boolean role flag.
    # Replace the snapshot in one assignment so re-serving and restart readers see one generation.
    credentials = {
      key: value for key, value in verified_grants.items()
      if key in _PRIVATE_KEYS and isinstance(value, str) and value.strip()
      and (supervisor or (key != _MQTT_SIGNING_KEY and not key.startswith(_TUNNEL_PREFIX)))
    }
    if credentials.get(_MQTT_SIGNING_KEY) == "null":
      credentials.pop(_MQTT_SIGNING_KEY)  # Only an actual issuer key belongs to a grant generation.
    broker = _mqtt_assignment(verified_grants)  # Validate even when no transport has been constructed yet.
    with self.__refresh_lock:
      previous, assigned = self.__latest or (self.__local, None)
      local_updater = {key: value for key, value in self.__local.items() if key == 'EE_GITVER'}
      if broker is None:
        # A healthy prior broker can coexist with freshly authorized independent credentials from this reply.
        updated = {key: value for key, value in credentials.items() if key != ENVIRONMENT.EE_MQTT
                   and (assigned or previous.get(key) == value)
                   and (key != _MQTT_SIGNING_KEY or previous.get(key) == value)}  # Never take a new signer from a partial reply.
        if ENVIRONMENT.EE_MQTT in previous:
          updated[ENVIRONMENT.EE_MQTT] = previous[ENVIRONMENT.EE_MQTT]  # The old broker still owns this password.
        self.__remember_retired(previous, updated, local_updater)
        if assigned is None:
          self.__local = {**updated, **local_updater}  # Bootstrap cannot grant new values from a partial response.
        else:
          self.__latest = updated, assigned  # Omitted values include role reductions among protocol oracles.
        return None  # The caller leaves the existing broker environment untouched and retries.
      self.__remember_retired(previous, credentials, local_updater)
      self.__latest = credentials, broker  # Bind the password to the service assigned in the same reply.
      self.__local = local_updater  # The remaining bootstrap values can be matched through fingerprints alone.
    settings = {key: value for key, value in verified_grants.items() if key not in _PRIVATE_KEYS}  # Keep private grants scoped.
    if broker:
      # Strict config replacement and old environment readers must see the same identity as the holder.
      settings.update({key: broker[key] for key in (*_MQTT_IDENTITY_FIELDS.values(), ENVIRONMENT.EE_MQTT_HOSTS)})
    return settings

  def get(self, key):
    """Read one credential for an authorized consumer.

    Parameters
    ----------
    key : str
      Stock dAuth credential name.

    Returns
    -------
    str or None
      The applicable credential, if configured or granted.

    Examples
    --------
    >>> RuntimeDauthCredentials().get("EE_MQTT_HOST") is None
    True
    """
    return self.snapshot((key,)).get(key)  # Use the same fallback rule as an issuer reading a set of keys.

  def snapshot(self, keys):
    """Read a set of scoped credentials from one grant generation.

    Parameters
    ----------
    keys : iterable of str
      Credential names the recipient or component may use.

    Returns
    -------
    dict
      Configured or currently granted values for the requested names.

    Examples
    --------
    >>> RuntimeDauthCredentials().snapshot(("EE_MQTT_HOST",))
    {}
    """
    latest = self.__latest  # Read the reference once across this whole response or handoff.
    grants = self.__local if latest is None else latest[0]
    keys = tuple(keys)  # Allow the caller to supply an iterator of permitted names.
    result = {key: grants[key] for key in keys if grants.get(key, "").strip()}
    if "EE_GITVER" in keys and "EE_GITVER" not in result and self.__local.get("EE_GITVER", "").strip():
      result["EE_GITVER"] = self.__local["EE_GITVER"]  # An absent grant preserves the optional local token.
    return result

  def redaction_values(self):
    """Return literals for process and diagnostic redactors.

    Parameters
    ----------
    None

    Returns
    -------
    frozenset
      Bootstrap and current credential literals plus the retired fingerprint matcher.

    Examples
    --------
    >>> isinstance(RuntimeDauthCredentials().redaction_values(), frozenset)
    True
    """
    # A configured alias may still contain a bootstrap or previously granted value.
    latest = self.__latest
    granted = {} if latest is None else latest[0]
    relay_passwords = (_relay_credentials(self.__local)[1], _relay_credentials(granted)[1])
    known = frozenset(value for value in (*self.__local.values(), *granted.values(), *relay_passwords) if value)
    return known | {self.__retired}  # Callers can match retired values only in supplied text.

  def mqtt_parameters(self, params):
    """Resolve the current node MQTT profile for the final connection parameters.

    Parameters
    ----------
    params : dict
      Actual broker parameters after caller overrides.

    Returns
    -------
    dict or None
      Independent transport parameters when the password belongs to this broker.

    Examples
    --------
    >>> RuntimeDauthCredentials().mqtt_parameters({}) is None
    True
    """
    latest = self.__latest  # Keep the password, endpoint and candidate hosts from one generation.
    credentials, broker = (self.__local, self.__local_mqtt) if latest is None else latest
    password = credentials.get(ENVIRONMENT.EE_MQTT)
    if not password or not password.strip():
      return None
    if latest is not None and not all(broker.get(key) for key in _MQTT_IDENTITY_FIELDS.values()):
      return None  # An incomplete assignment cannot authorize a destination for the password.
    for field, key in _MQTT_IDENTITY_FIELDS.items():
      value = broker.get(key)
      actual = params.get(field)
      if latest is not None and field == COMMS.PORT:
        actual = _mqtt_port(actual)  # Use the same parser as the verified assignment.
      if value and str(actual) != str(value):
        return None  # A custom broker or login requires its own configured password.
    secured = broker.get(ENVIRONMENT.EE_MQTT_SECURED)
    if secured is None:
      secured = broker.get(ENVIRONMENT.EE_SECURED)
    if str(secured).strip().upper() in ("TRUE", "1") and str(params.get(COMMS.SECURED)).strip().upper() not in ("TRUE", "1"):
      return None  # An explicit transport downgrade must not send a TLS grant in plaintext.

    resolved = {**params, COMMS.PASS: password}
    assigned_hosts = broker.get(ENVIRONMENT.EE_MQTT_HOSTS) or []
    if COMMS.HOSTS not in params:
      # Explicitly record the assigned fallback list, including an empty list, for embedded SDK consumers.
      if latest is not None or broker.get(ENVIRONMENT.EE_MQTT_HOST):
        resolved[COMMS.HOSTS] = list(assigned_hosts) if isinstance(assigned_hosts, tuple) else assigned_hosts
      else:
        resolved[COMMS.HOSTS] = []
    elif latest is not None:
      hosts = params[COMMS.HOSTS] or []
      if isinstance(hosts, str):
        hosts = json.loads(hosts)
      if isinstance(assigned_hosts, str):
        assigned_hosts = json.loads(assigned_hosts)
      if not isinstance(hosts, (list, tuple)) or not isinstance(assigned_hosts, (list, tuple)):
        raise ValueError("MQTT HOSTS must be a list of nonempty hostnames")
      allowed = (params[COMMS.HOST], *assigned_hosts)
      if any(not isinstance(host, str) or host.strip() not in allowed for host in hosts):
        raise ValueError("MQTT HOSTS includes an endpoint outside the assigned broker profile")
    return resolved

  def r1fs_parameters(self):
    """Return only the inputs needed by one R1FS constructor.

    Decode the relay account as the SDK's legacy environment reader does. An
    omitted or invalid relay credential disables authenticated relay actions.

    Parameters
    ----------
    None

    Returns
    -------
    dict
      Private arguments accepted by the existing SDK R1FS engine.

    Examples
    --------
    >>> 'base64_swarm_key' in RuntimeDauthCredentials().r1fs_parameters()
    True
    """
    latest = self.__latest  # Take both inputs from the same reply.
    grants = self.__local if latest is None else latest[0]
    user, password = _relay_credentials(grants)
    return {
      "base64_swarm_key": grants.get("EE_SWARM_KEY_CONTENT_BASE64") or "",
      "ipfs_api_key_username": user,
      "ipfs_api_key_password": password,
    }


def get_dauth_credentials(shmem):
  """Find the private credential holder for this node.

  Parameters
  ----------
  shmem : dict or None
    Node runtime services, or None for a standalone consumer.

  Returns
  -------
  RuntimeDauthCredentials or None
    This node's holder if initialized.

  Examples
  --------
  >>> get_dauth_credentials({}) is None
  True
  """
  return (shmem or {}).get(DAUTH_CREDENTIALS_KEY)  # Standalone plugin and manager harnesses have no holder.


def dauth_redaction_values(shmem):
  """Provide extra values to existing node redactors.

  Parameters
  ----------
  shmem : dict or None
    Node runtime services.

  Returns
  -------
  iterable
    Active literals and retired fingerprints for process and diagnostic redactors.

  Examples
  --------
  >>> list(dauth_redaction_values({}))
  []
  """
  holder = get_dauth_credentials(shmem)
  return holder.redaction_values() if holder is not None else ()  # Keep standalone callers compatible.


def node_mqtt_parameters(shmem, params):
  """Resolve the stock MQTT password for a transport's private configuration.

  Parameters
  ----------
  shmem : dict or None
    Node runtime services.
  params : dict
    Broker settings selected by the caller.

  Returns
  -------
  dict
    Parameters for the MQTT transport.

  Examples
  --------
  >>> node_mqtt_parameters({}, {"PASS": "custom"})
  {'PASS': 'custom'}
  """
  holder = get_dauth_credentials(shmem)
  if holder is not None and params.get(COMMS.PASS) == MQTT_PASSWORD_REF:
    # Keep the shared mapping reference-only and report a safe local configuration path for custom brokers.
    resolved = holder.mqtt_parameters(params)
    if resolved is None:
      raise ValueError("Required MQTT credential EE_MQTT is unavailable for this broker. "
                       "Configure a broker-specific credential for a custom connection.")
    return resolved
  if holder is not None and COMMS.HOSTS not in params:
    # A custom node account can name its own fallback list. Suppress inherited SDK defaults.
    return {**params, COMMS.HOSTS: []}
  return params  # Preserve explicit fallback lists and legacy or standalone configuration.
