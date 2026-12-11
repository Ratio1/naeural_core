import os

from naeural_core import constants as ct
from naeural_core.config.runtime_dauth_credentials import get_dauth_credentials
from naeural_core.business.mixins_base.tunnel_engine_mixin import _TunnelEngineMixin


CLOUDFLARE_DEFAULT_PARAMETERS = {
  "CLOUDFLARE_TOKEN": None,
  "CLOUDFLARE_PROTOCOL": "http",
}


class _CloudflareMixinPlugin(_TunnelEngineMixin):
  """
  A plugin which exposes all of its methods marked with @endpoint through
  fastapi as http endpoints, and further tunnels traffic to this interface
  via cloudflare.

  The @endpoint methods can be triggered via http requests on the web server
  and will be processed as part of the business plugin loop.
  """
  """CLOUDFLARE UTILS METHODS"""
  if True:
    def _get_cloudflare_start_command(self):
      """Build the Cloudflare web-app launch command.

      The managed tunnel command names a standard-input token file. The
      caller supplies the configured credential separately.

      Parameters
      ----------
      None

      Returns
      -------
      str
        Managed or tokenless Cloudflare command line.

      Examples
      --------
      >>> plugin._get_cloudflare_start_command()  # doctest: +SKIP

      Notes
      -----
      Both forms use the configured local origin protocol. The tokenless form
      omits the managed run subcommand and token-file option.
      """
      # The presence of a configured token still selects a managed tunnel.
      token = self.get_cloudflare_token()
      # The configured origin protocol also applies to tokenless tunnels.
      protocol = self.get_cloudflare_protocol()
      if token is not None:
        # The subprocess receives the value on stdin, so the command is safe in a status payload.
        return f"cloudflared tunnel --no-autoupdate run --token-file /dev/stdin --url {protocol}://127.0.0.1:{self.port}"
      return f"cloudflared tunnel --no-autoupdate --url {protocol}://127.0.0.1:{self.port}"
  """END CLOUDFLARE UTILS METHODS"""

  """RETRIEVE CLOUDFLARE SPECIFIC CONFIGURATION_PARAMETERS"""
  if True:
    def get_cloudflare_token(self):
      """Resolve the Cloudflare token for this particular connector.

      Each stock admin instance may resolve only its own credential reference.
      A normal literal token supplied by an operator remains a plugin setting.

      Parameters
      ----------
      None

      Returns
      -------
      str or None
        Token for the managed launch, if configured or currently granted.

      Examples
      --------
      >>> plugin.get_cloudflare_token()  # doctest: +SKIP
      """
      # Here .get is used because init_endpoints goes through every method to find all
      # endpoints. Because this method is used by the property method app_url_cloudflare it was
      # called during the search
      token = self.get_tunnel_engine_parameters().get("CLOUDFLARE_TOKEN")
      if not isinstance(token, str) or not token.startswith("$EE_CLOUDFLARE_TOKEN_"):
        return token  # Keep explicit tunnel configuration available to its original consumer.
      signature = getattr(self, '_signature', None)
      allowed_key = getattr(ct, 'DAUTH_CLOUDFLARE_KEYS', {}).get(signature)
      if (allowed_key is None or token != "$" + allowed_key
          or getattr(self, '_stream_id', None) != ct.CONST_ADMIN_PIPELINE_NAME
          or getattr(self, 'cfg_instance_id', None) != f"{signature}_INST"):
        return None  # A configuration reference by itself does not authorize receipt of the token.
      credentials = get_dauth_credentials(getattr(self, 'global_shmem', None))
      return credentials.get(allowed_key) if credentials is not None else os.getenv(allowed_key)
    
    def get_cloudflare_protocol(self):
      """
      Retrieve the Cloudflare protocol from the configuration parameters.
      If not set, it returns "http".
      """
      protocol = self.get_tunnel_engine_parameters().get("CLOUDFLARE_PROTOCOL")
      if protocol is None:
        protocol = "http"
      return protocol
  """END RETRIEVE CLOUDFLARE SPECIFIC CONFIGURATION_PARAMETERS"""

  """BASE CLASS METHODS"""
  if True:
    @property
    def app_url_cloudflare(self):
      return None if self.get_cloudflare_token() is not None or not hasattr(self,
                                                                            '_CloudflareMixinPlugin__app_url') else self.__app_url
    def get_default_tunnel_engine_parameters_cloudflare(self):
      return CLOUDFLARE_DEFAULT_PARAMETERS

    def reset_tunnel_engine_cloudflare(self):
      """
      Reset the tunnel engine by stopping any existing tunnel and clearing the configuration.
      """
      super(_CloudflareMixinPlugin, self).reset_tunnel_engine()
      self.__app_url = None
      return

    def maybe_init_tunnel_engine_cloudflare(self):
      super(_CloudflareMixinPlugin, self).maybe_init_tunnel_engine()
      return

    def maybe_start_tunnel_engine_cloudflare(self):
      super(_CloudflareMixinPlugin, self).maybe_start_tunnel_engine()
      return

    def maybe_stop_tunnel_engine_cloudflare(self):
      super(_CloudflareMixinPlugin, self).maybe_stop_tunnel_engine()
      return

    def get_setup_commands_cloudflare(self):
      super(_CloudflareMixinPlugin, self).get_setup_commands()
      return

    def get_start_commands_cloudflare(self):
      super_start_commands = super(_CloudflareMixinPlugin, self).get_start_commands()

      if self.cfg_tunnel_engine_enabled:
        super_start_commands = super_start_commands + [self._get_cloudflare_start_command()]
      # endif tunnel engine enabled
      return super_start_commands

    def check_valid_tunnel_engine_config_cloudflare(self):
      """
      Check if the tunnel engine configuration is valid.
      If the Cloudflare token is not set, it raises an error.
      """
      is_valid, msg = True, None
      token = self.get_cloudflare_token()
      if token is None or token == "":
        msg = "Cloudflare token is not set."
        msg += "Please set the `CLOUDFLARE_TOKEN` parameter in your configuration."
        is_valid = False
      # endif token is None
      return is_valid, msg

    def on_log_handler_cloudflare(self, text, key=None):
      """
      Handle log messages from the Cloudflare tunnel.
      This method can be overridden in subclasses to handle logs differently.
      """
      super(_CloudflareMixinPlugin, self).on_log_handler(text, key)
      if hasattr(self, '_CloudflareMixinPlugin__app_url') and self.__app_url is not None:
        # URL already set, no need to process further
        return
      # Define a regular expression pattern to match the URL format
      url_pattern = r'https://[a-z0-9-]+\.trycloudflare\.com'
      match = self.re.search(url_pattern, text)

      if match:
        self.__app_url = match.group(0)
        self.P(f"Cloudflare tunnel started successfully on: {self.__app_url}", color="green")
      return
  """END BASE CLASS METHODS"""

