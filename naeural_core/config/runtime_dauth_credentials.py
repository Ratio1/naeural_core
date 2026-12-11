"""Hold the node's stock dAuth credentials outside configuration and environment."""

import base64
import os

from ratio1.const.base import dAuth


DAUTH_CREDENTIALS_KEY = "_runtime_dauth_credentials"
_TUNNEL_PREFIX = "EE_CLOUDFLARE_TOKEN_"
MQTT_PASSWORD_REF = "$EE_MQTT"
GIT_TOKEN_REF = "$EE_GITVER"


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
    self.__latest = None  # No oracle has replaced local bootstrap inputs yet.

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
    broker = tuple(verified_grants.get(key) for key in ("EE_MQTT_HOST", "EE_MQTT_USER", "EE_MQTT_PORT"))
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
    frozenset of str
      Known bootstrap and current credential literals.

    Examples
    --------
    >>> isinstance(RuntimeDauthCredentials().redaction_values(), frozenset)
    True
    """
    # A configured alias may still contain a bootstrap value superseded by dAuth.
    latest = self.__latest
    granted = {} if latest is None else latest[0]
    relay_password = self.r1fs_parameters()['ipfs_api_key_password']
    return frozenset(value for value in (*self.__local.values(), *granted.values(), relay_password) if value)

  def mqtt_password(self, params):
    """Select the node password for its configured or assigned broker.

    Parameters
    ----------
    params : dict
      Actual connection parameters after caller overrides.

    Returns
    -------
    str or None
      Credential only when the transport matches the assigned service.

    Examples
    --------
    >>> RuntimeDauthCredentials().mqtt_password({}) is None
    True
    """
    latest = self.__latest
    if latest is None:
      local_password = self.__local.get("EE_MQTT")  # The operator supplied the local transport configuration.
      return local_password if local_password and local_password.strip() else None
    credentials, broker = latest
    for key, value in zip(("HOST", "USER", "PORT"), broker):
      if value is not None and str(params.get(key)) != str(value):
        return None  # An unrelated transport must have its own explicit credential.
    return credentials.get("EE_MQTT")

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
    relay_key = grants.get("EE_IPFS_API_KEY_BASE64")
    user, password = "", ""  # Empty arguments keep the SDK from falling back to a later environment copy.
    if relay_key:
      try:
        account, separator, secret = base64.b64decode(relay_key, validate=True).decode("utf-8").partition(":")
        if account and separator and secret:
          user, password = account, secret  # A partial or malformed account never reaches the transport.
      except ValueError:
        pass  # The R1FS engine reports unavailable relay authentication without printing the input.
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
  iterable of str
    Literals to omit from an environment or redact from diagnostics.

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
  if holder is not None and params.get("PASS") == MQTT_PASSWORD_REF:
    # Keep the canonical shared mapping reference-only and do not send a literal placeholder to MQTT.
    password = holder.mqtt_password(params)
    if not password:
      raise ValueError("Required MQTT credential EE_MQTT is unavailable for this broker")
    return {**params, "PASS": password}
  return params  # Explicit connection settings and standalone consumers keep their existing behavior.
