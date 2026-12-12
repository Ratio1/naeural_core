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
_TUNNEL_PREFIX = "EE_CLOUDFLARE_TOKEN_"
MQTT_PASSWORD_REF = "$EE_MQTT"
GIT_TOKEN_REF = "$EE_GITVER"
_MQTT_IDENTITY_FIELDS = {
  COMMS.HOST: ENVIRONMENT.EE_MQTT_HOST,
  COMMS.USER: ENVIRONMENT.EE_MQTT_USER,
  COMMS.PORT: ENVIRONMENT.EE_MQTT_PORT,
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
  >>> holder.accept({"EE_SUPERVISOR": False})
  >>> holder.get("EE_MQTT") is None
  True
  """

  def __init__(self):
    # Move only the known stock credentials out of the node's inherited environment.
    self.__local = {key: os.environ.pop(key) for key in dAuth.DAUTH_CREDENTIAL_ENV_KEYS if key in os.environ}
    self.__local_mqtt = {key: os.getenv(key) for key in (*_MQTT_IDENTITY_FIELDS.values(), ENVIRONMENT.EE_MQTT_HOSTS)}
    self.__latest = None  # No oracle has replaced local bootstrap inputs yet.
    self.__refresh_lock = Lock()  # A concurrent replacement must retire each preceding generation once.
    self.__retired = RetiredCredentialFingerprints()  # This is consulted only for redaction.

  def accept(self, verified_grants):
    """Replace the node's grant snapshot after an accepted reply.

    An ordinary node cannot retain tunnel grants from an earlier oracle role.

    Parameters
    ----------
    verified_grants : dict
      Grant fields from the authenticated SDK return value.

    Returns
    -------
    None

    Examples
    --------
    >>> RuntimeDauthCredentials().accept({"EE_SUPERVISOR": False})
    """
    supervisor = verified_grants.get("EE_SUPERVISOR") is True  # Stock dAuth signs a boolean role flag.
    # Replace the snapshot in one assignment so re-serving and restart readers see one generation.
    credentials = {
      key: value for key, value in verified_grants.items()
      if key in dAuth.DAUTH_CREDENTIAL_ENV_KEYS and isinstance(value, str) and value.strip()
      and (supervisor or not key.startswith(_TUNNEL_PREFIX))
    }
    # Capture routing and trust requirements from the same reply as the password.
    broker = {key: verified_grants.get(key) for key in (
      *_MQTT_IDENTITY_FIELDS.values(), ENVIRONMENT.EE_MQTT_HOSTS, ENVIRONMENT.EE_SECURED, ENVIRONMENT.EE_MQTT_SECURED
    )}
    hosts = broker[ENVIRONMENT.EE_MQTT_HOSTS]
    if isinstance(hosts, list):
      broker[ENVIRONMENT.EE_MQTT_HOSTS] = tuple(hosts)  # Keep the accepted candidate sequence immutable.
    with self.__refresh_lock:
      if self.__latest is not None:
        previous = self.__latest[0]
        retired = set(previous.values()) - set(credentials.values())
        if previous.get("EE_IPFS_API_KEY_BASE64") != credentials.get("EE_IPFS_API_KEY_BASE64"):
          retired.add(_relay_credentials(previous)[1])  # A launcher alias may contain the decoded password.
        retired.discard("")  # An absent relay value is not a credential.
        if retired:
          self.__retired.remember(retired)  # Record before publishing the replacement generation.
      self.__latest = credentials, broker  # Bind the password to the service assigned in the same reply.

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
      if value and str(params.get(field)) != str(value):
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
