"""Regressions for scoped dAuth startup credentials and node rotation."""

import base64
import os
import traceback
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import MethodType, SimpleNamespace
from unittest.mock import Mock, patch

from naeural_core.business.base.web_app.base_tunnel_engine_plugin import BaseTunnelEnginePlugin
from naeural_core.business.base.web_app.base_web_app_plugin import BaseWebAppPlugin
from naeural_core.business.mixins_libs.ngrok_mixin import _NgrokMixinPlugin, ngrok
from naeural_core.config.config_manager import ConfigManager
from naeural_core.config.runtime_dauth_credentials import (
  DAUTH_CREDENTIALS_KEY, STARTUP_CREDENTIAL_ENV_NAMES, RuntimeDauthCredentials,
  dauth_redaction_values, get_node_local_credential, node_mqtt_parameters, resolve_minio_credential_refs,
)
from naeural_core.serving.base.base_serving_process import ModelServingProcess
from naeural_core.utils.process_credentials import (
  child_environment, redact_command, redact_environment_value, remove_credential_aliases,
)
from ratio1.logging.base_logger import BaseLogger


def _mqtt_grant(password, **values):
  """Build a synthetic broker assignment.

  Parameters
  ----------
  password : str
    Synthetic password for the assigned broker account.
  **values : dict
    Other signed settings or replacements for default fixture fields.

  Returns
  -------
  dict
    Profile in the same shape as an authenticated dAuth reply.

  Examples
  --------
  >>> _mqtt_grant('synthetic-value')['EE_MQTT_PORT']
  8883
  """
  return {'EE_MQTT': password, 'EE_MQTT_HOST': 'broker', 'EE_MQTT_USER': 'account', 'EE_MQTT_PORT': 8883, **values}


class TestRuntimeDauthCredentials(unittest.TestCase):
  """Check credential custody across local bootstrap and new grant generations."""

  def test_all_startup_credentials_move_without_extending_dauth_grants(self):
    """Exercise the SDK-backed Core path with local, retired and granted values.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> TestRuntimeDauthCredentials('test_all_startup_credentials_move_without_extending_dauth_grants').run()  # doctest: +SKIP
    """
    oracle = 'EE_ORACLE_R1FS_SECRET'
    env = {name: 'synthetic-' + name for name in STARTUP_CREDENTIAL_ENV_NAMES - {oracle}}
    env.update(live_marker='preserved', INFERENCE_API_TOKEN='synthetic-inference-a, synthetic-inference-b',
               EE_NGROK_AUTH_TOKEN='', ee_hf_token='synthetic-unused-case')
    dotenv = {'EE_HF_TOKEN': 'synthetic-dotenv', oracle: 'synthetic-oracle', 'FILE_MARKER': 'preserved'}
    with patch.dict(os.environ, env, clear=True), patch('ratio1.bc.base.BaseBlockEngine.capture_startup_oracle_secret') as capture:
      runtime = RuntimeDauthCredentials(private_startup=True, dotenv=dotenv)
      shmem = {DAUTH_CREDENTIALS_KEY: runtime}
      self.assertEqual(capture.call_args.kwargs['dotenv_value'], dotenv[oracle])  # Oracle custody goes directly to SDK.
      self.assertEqual(dict(os.environ), {'live_marker': 'preserved', 'FILE_MARKER': 'preserved'})
      self.assertEqual(get_node_local_credential(shmem, 'EE_HF_TOKEN'), dotenv['EE_HF_TOKEN'])
      self.assertEqual(get_node_local_credential(shmem, 'EE_NGROK_AUTH_TOKEN', 'default'), '')
      self.assertIsNone(get_node_local_credential(shmem, oracle))
      self.assertIsNone(get_node_local_credential(shmem, 'EE_MQTT'))
      self.assertIsNone(runtime.get('EE_HF_TOKEN'))  # Local service accounts never become grants.
      settings = runtime.accept(_mqtt_grant('synthetic-rotated-mqtt', EE_HF_TOKEN='synthetic-unexpected-remote'))
      self.assertNotIn('EE_HF_TOKEN', settings)  # A signed extra cannot re-export or change the local value.
      self.assertEqual(get_node_local_credential(shmem, 'EE_HF_TOKEN'), dotenv['EE_HF_TOKEN'])
      self.assertEqual(runtime.get('EE_MQTT'), 'synthetic-rotated-mqtt')
      aliases = {'COPY_A': env['EE_HF_TOKEN'], 'COPY_B': env['ee_hf_token'], 'COPY_C': 'synthetic-inference-b'}
      self.assertEqual(child_environment(aliases, extra_values=runtime.redaction_values()), {})

  def test_scoped_serving_and_minio_references(self):
    """Verify worker access and storage-only expansion of exact references.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> TestRuntimeDauthCredentials('test_scoped_serving_and_minio_references').run()  # doctest: +SKIP
    """
    worker = SimpleNamespace(STARTUP_CREDENTIAL_NAMES=('EE_HF_TOKEN',),
                             _startup_local_credentials={'EE_HF_TOKEN': 'synthetic-worker'})
    lookup = MethodType(ModelServingProcess.get_node_local_credential, worker)
    self.assertEqual(lookup('EE_HF_TOKEN'), 'synthetic-worker')
    self.assertIsNone(lookup('EE_MQTT'))
    config = {'ACCESS_KEY': '$EE_MINIO_ACCESS_KEY', 'SECRET_KEY': '$EE_MINIO_MONITOR_SECRET_KEY',
              'endpoint': 'storage.invalid'}
    resolved = resolve_minio_credential_refs(config, {'EE_MINIO_ACCESS_KEY': 'synthetic-storage'}.get)
    self.assertEqual(config['ACCESS_KEY'], '$EE_MINIO_ACCESS_KEY')  # Shared config preserves the reference.
    self.assertEqual(resolved['ACCESS_KEY'], 'synthetic-storage')
    self.assertEqual(resolved['SECRET_KEY'], config['SECRET_KEY'])  # Monitor authority stays separate.

  def test_minio_startup_requires_usable_configured_credentials(self):
    """Validate private uploader credentials before loading streams.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> case.test_minio_startup_requires_usable_configured_credentials()  # doctest: +SKIP
    """
    access = "$EE_MINIO_ACCESS_KEY"
    secret = "$EE_MINIO_SECRET_KEY"
    for fields, supplied, optional, unavailable in (
      ({"ACCESS_KEY": access, "SECRET_KEY": secret}, {"EE_MINIO_SECRET_KEY": "synthetic-secret"}, False, True),
      ({"ACCESS_KEY": access, "SECRET_KEY": secret}, {"EE_MINIO_ACCESS_KEY": "synthetic-access"}, False, True),
      ({"ACCESS_KEY": access, "SECRET_KEY": secret}, {"EE_MINIO_ACCESS_KEY": " ", "EE_MINIO_SECRET_KEY": "ok"}, True, True),
      ({"ACCESS_KEY": secret, "SECRET_KEY": secret}, {"EE_MINIO_SECRET_KEY": "synthetic-secret"}, False, True),
      ({"ACCESS_KEY": "synthetic-direct"}, {}, False, True),
      ({"ACCESS_KEY": "$EE_CUSTOM_UPLOAD", "SECRET_KEY": "synthetic-direct"}, {"EE_CUSTOM_UPLOAD": " "}, False, True),
      ({"access_key": access, "secret_key": secret}, {"EE_MINIO_ACCESS_KEY": "ok", "EE_MINIO_SECRET_KEY": "ok"}, False, False),
      ({"ACCESS_KEY": "", "SECRET_KEY": "", "ENDPOINT": ""}, {}, False, False),
      ({}, {}, False, False),
    ):
      with self.subTest(fields=fields, optional=optional), patch.dict(os.environ, supplied, clear=True):
        manager = ConfigManager.__new__(ConfigManager)
        manager._fn_app_config = "config_app.txt"
        manager.shmem = {DAUTH_CREDENTIALS_KEY: RuntimeDauthCredentials(private_startup=True)}
        manager.P = Mock()
        manager.load_streams_configurations = Mock()
        uploader = {"ENDPOINT": "store.invalid", **fields}
        manager.log = SimpleNamespace(
          load_data_json=lambda **_: {"FILE_UPLOAD": {"TYPE": "minio", "CONFIG_UPLOADER": uploader, "OPTIONAL": optional}},
          replace_secrets=BaseLogger.replace_secrets,
        )
        if unavailable and not optional:
          with self.assertRaisesRegex(ValueError, "Required MinIO uploader credential.*EE_MINIO_"):
            manager.load()
          manager.load_streams_configurations.assert_not_called()
          continue
        manager.load()
        manager.load_streams_configurations.assert_called_once()
        if unavailable:
          self.assertIs(manager.cfg_app_file_upload["ENABLED"], False)
          self.assertEqual(manager.cfg_app_file_upload["CONFIG_UPLOADER"], {})
        else:
          self.assertEqual(manager.cfg_app_file_upload["CONFIG_UPLOADER"], {"ENDPOINT": "store.invalid", **fields})

  def test_ngrok_debug_and_sdk_errors_keep_startup_token_private(self):
    """Use the real ngrok startup hook with a private token and debug enabled.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> TestRuntimeDauthCredentials('test_ngrok_debug_and_sdk_errors_keep_startup_token_private').run()  # doctest: +SKIP
    """
    token = 'synthetic-ngrok-startup-token'
    with patch.dict(os.environ, {'EE_NGROK_AUTH_TOKEN': token}):
      runtime = RuntimeDauthCredentials(private_startup=True)
      self.assertNotIn('EE_NGROK_AUTH_TOKEN', os.environ)  # The API must use the private reader.

    plugin = _NgrokMixinPlugin()
    plugin.cfg_debug_web_app = plugin.cfg_tunnel_engine_enabled = True
    plugin.cfg_tunnel_engine_parameters = {'NGROK_DOMAIN': 'http://fixture.invalid'}
    plugin.get_default_tunnel_engine_parameters = plugin.get_default_tunnel_engine_parameters_ngrok
    plugin.global_shmem = {DAUTH_CREDENTIALS_KEY: runtime}
    plugin.os_environ = {}  # No environment fallback can satisfy this test.
    plugin.port, plugin.unique_identification, plugin._signature = 8080, 'ngrok-fixture', 'fixture'
    plugin.tunnel_engine_initiated = plugin.tunnel_engine_started = False
    plugin.P = Mock()

    with patch.object(ngrok, 'set_auth_token') as configure, patch.object(ngrok, 'forward') as forward:
      plugin.maybe_init_tunnel_engine_ngrok()
      plugin.maybe_start_tunnel_engine_ngrok()
      configure.assert_called_once_with(token)
      forward.assert_called_once_with(authtoken=token, addr=8080, domain='fixture.invalid', proto='http')
      self.assertTrue(plugin.tunnel_engine_started)
      debug = next(call.args[0] for call in plugin.P.call_args_list if 'Ngrok tunnel kwargs:' in call.args[0])
      self.assertNotIn('authtoken', debug)  # Keep the route and port without publishing the private argument.
      self.assertIn('fixture.invalid', debug)
      self.assertIn('8080', debug)

      for adapter, reset, start in (
        (configure, 'tunnel_engine_initiated', plugin.maybe_init_tunnel_engine_ngrok),
        (forward, 'tunnel_engine_started', plugin.maybe_start_tunnel_engine_ngrok),
      ):
        setattr(plugin, reset, False)  # Repeat the corresponding normal startup transition.
        adapter.side_effect = ValueError('Fixture rejected ' + token)
        try:
          start()
        except RuntimeError:
          report = traceback.format_exc()  # The normal caller can still log the raised error safely.
          self.assertIn('Fixture rejected [REDACTED]', report)
          self.assertNotIn(token, report)
        else:
          self.fail('Provider failure must still propagate')

    self.assertFalse(plugin.tunnel_engine_started)
    self.assertTrue(all(token not in call.args[0] for call in plugin.P.call_args_list))

  def test_refresh_replaces_remote_grants_with_only_optional_git_fallback(self):
    """A fresh worker role clears oracle grants, including locally provisioned fallback."""
    cloudflare_key = 'EE_CLOUDFLARE_TOKEN_DAUTH_MANAGER'
    with patch.dict(os.environ, {'EE_GITVER': 'local-git', 'EE_MQTT': 'local-mqtt', cloudflare_key: 'local-tunnel'}, clear=True):
      holder = RuntimeDauthCredentials()
      self.assertEqual(holder.get(cloudflare_key), 'local-tunnel')
      self.assertFalse(os.environ)  # Only the explicitly provisioned stock inputs were present.
      holder.accept(_mqtt_grant('remote-mqtt', EE_SUPERVISOR=True, **{cloudflare_key: 'remote-tunnel'}))
      self.assertEqual(holder.snapshot(('EE_MQTT', cloudflare_key)), {
        'EE_MQTT': 'remote-mqtt', cloudflare_key: 'remote-tunnel',
      })
      self.assertNotIn('local-mqtt', holder.redaction_values())
      self.assertEqual(redact_command('prefix-local-mqtt', {}, holder.redaction_values()), 'prefix-[REDACTED]')
      holder.accept({'EE_SUPERVISOR': False, cloudflare_key: 'unentitled-tunnel'})
      self.assertEqual(holder.snapshot(('EE_MQTT', cloudflare_key, 'EE_GITVER')), {'EE_GITVER': 'local-git'})
      self.assertEqual(RuntimeDauthCredentials().snapshot(('EE_GITVER',)), {})  # A separate node sees no prior values.

  def test_mqtt_reference_stays_out_of_shared_config_and_is_broker_scoped(self):
    """Resolve only in the transport copy, and reject a broker or account mismatch."""
    with patch.dict(os.environ, clear=True):
      holder = RuntimeDauthCredentials()
      holder.accept({'EE_MQTT_HOST': 'broker', 'EE_MQTT_PORT': 8883, 'EE_MQTT_USER': 'account', 'EE_MQTT': 'canary'})
      shmem = {DAUTH_CREDENTIALS_KEY: holder}
      params = {'HOST': 'broker', 'PORT': '8883', 'USER': 'account', 'PASS': '$EE_MQTT'}
      self.assertEqual(node_mqtt_parameters(shmem, params)['PASS'], 'canary')
      self.assertEqual(params['PASS'], '$EE_MQTT')
      with self.assertRaisesRegex(ValueError, 'unavailable for this broker'):
        node_mqtt_parameters(shmem, {**params, 'HOST': 'other-broker'})
      self.assertEqual(remove_credential_aliases({'ALIAS': 'prefix-canary', 'MODE': 'local'},
                                                 dauth_redaction_values(shmem)), {'MODE': 'local'})

  def test_scoped_mqtt_fallbacks_and_custom_credentials(self):
    """Keep the received MQTT grant within the signed broker pool.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # A local broker uses a separate provisioned password and can define its own failover list.
    """
    with patch.dict(os.environ, clear=True):
      holder = RuntimeDauthCredentials()
      holder.accept({'EE_MQTT_HOST': 'broker', 'EE_MQTT_PORT': 8883, 'EE_MQTT_USER': 'account',
                     'EE_MQTT': 'synthetic', 'EE_MQTT_HOSTS': ['broker', 'alternate'], 'EE_SECURED': True})
      shmem = {DAUTH_CREDENTIALS_KEY: holder}
      params = {'HOST': 'broker', 'PORT': 8883, 'USER': 'account', 'PASS': '$EE_MQTT', 'SECURED': 1}
      self.assertEqual(node_mqtt_parameters(shmem, params)['HOSTS'], ['broker', 'alternate'])
      self.assertEqual(node_mqtt_parameters(shmem, {**params, 'HOSTS': []})['HOSTS'], [])
      with self.assertRaisesRegex(ValueError, 'outside the assigned broker profile'):
        node_mqtt_parameters(shmem, {**params, 'HOSTS': ['local-only']})
      with self.assertRaisesRegex(ValueError, 'broker-specific credential'):
        node_mqtt_parameters(shmem, {**params, 'SECURED': False})
      explicit = {**params, 'HOST': 'local-only', 'PASS': 'locally-provisioned', 'SECURED': False}
      self.assertEqual(node_mqtt_parameters(shmem, explicit), {**explicit, 'HOSTS': []})
      custom_failover = {**explicit, 'HOSTS': ['local-fallback']}
      self.assertEqual(node_mqtt_parameters(shmem, custom_failover), custom_failover)
      self.assertEqual(params['PASS'], '$EE_MQTT')

  def test_incomplete_broker_reply_still_applies_independent_role_and_grant_changes(self):
    """Apply verified oracle grant changes independently of a rejected broker assignment.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # A protocol oracle can lose its dAuth-only grant and still get ordinary oracle tunnels.
    """
    dAuth_tunnel = 'EE_CLOUDFLARE_TOKEN_DAUTH_MANAGER'
    protocol_tunnel = 'EE_CLOUDFLARE_TOKEN_DEEPLOY_MANAGER'
    with patch.dict(os.environ, {'EE_GITVER': 'local-updater'}, clear=True):
      holder = RuntimeDauthCredentials()
      partial = _mqtt_grant('unusable-profile-secret', EE_MQTT_HOST='', EE_SUPERVISOR=True, **{
        protocol_tunnel: 'rotated-protocol-tunnel', 'EE_IPFS_API_KEY_BASE64': None,
      })
      self.assertIsNone(holder.accept(partial))
      self.assertIsNone(holder.get(protocol_tunnel))  # An initial unusable profile still needs bootstrap.
      broker_pass = 'previous-broker-password'
      relay = base64.b64encode(b'user:withdrawn-relay-password').decode()
      holder.accept(_mqtt_grant(broker_pass, EE_GITVER='remote-updater', EE_SUPERVISOR=True, **{
        dAuth_tunnel: 'withdrawn-dauth-tunnel', protocol_tunnel: 'previous-protocol-tunnel',
        'EE_IPFS_API_KEY_BASE64': relay,
      }))
      self.assertIsNone(holder.accept(partial))
      self.assertEqual(holder.get('EE_MQTT'), broker_pass)
      self.assertEqual(holder.get(protocol_tunnel), 'rotated-protocol-tunnel')
      self.assertIsNone(holder.get(dAuth_tunnel))  # The signed protocol role survived, but dAuth membership did not.
      self.assertIsNone(holder.get('EE_IPFS_API_KEY_BASE64'))  # Explicitly withdrawn independent grants also expire.
      self.assertEqual(holder.get('EE_GITVER'), 'local-updater')
      known = holder.redaction_values()
      for secret in ('withdrawn-dauth-tunnel', 'previous-protocol-tunnel', 'withdrawn-relay-password'):
        self.assertNotIn(secret, known)
        self.assertEqual(redact_command(secret.upper(), {}, known), '[REDACTED]')

  def test_signed_port_defaults_only_for_a_complete_identity(self):
    """Normalize stock unprovisioned port values and reject explicit invalid ports.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # A signed hostname, user and credential authorize the default TLS port together.
    """
    with patch.dict(os.environ, clear=True):
      holder = RuntimeDauthCredentials()
      assigned = _mqtt_grant('synthetic-password', EE_SECURED=True)
      params = {'HOST': 'broker', 'USER': 'account', 'PASS': '$EE_MQTT', 'SECURED': True, 'PORT': '8883'}
      omitted_port = {key: value for key, value in assigned.items() if key != 'EE_MQTT_PORT'}
      port_variants = [omitted_port, *({**assigned, 'EE_MQTT_PORT': value} for value in (None, '', ' \t ', ' 08883 '))]
      for settings in port_variants:
        with self.subTest(port=settings.get('EE_MQTT_PORT')):
          self.assertEqual(holder.accept(settings)['EE_MQTT_PORT'], 8883)
          self.assertEqual(holder.mqtt_parameters(params)['PASS'], 'synthetic-password')
      for value in (False, True, 0, 65536, 8883.0, 'not-a-port', 'null', '8883.0'):
        with self.subTest(invalid_port=value):
          self.assertIsNone(holder.accept({**assigned, 'EE_MQTT_PORT': value}))
          self.assertEqual(holder.mqtt_parameters(params)['PASS'], 'synthetic-password')
      for field in ('EE_MQTT_HOST', 'EE_MQTT_USER', 'EE_MQTT'):
        with self.subTest(missing_field=field):
          self.assertIsNone(holder.accept({**assigned, field: '', 'EE_MQTT_PORT': ''}))
          self.assertEqual(holder.mqtt_parameters(params)['PASS'], 'synthetic-password')

  def test_r1fs_arguments_are_fresh_and_include_no_other_grants(self):
    """Pass only the swarm key and decoded relay credentials to a serving worker."""
    relay = base64.b64encode(b'relay-user:relay-pass').decode()
    with patch.dict(os.environ, clear=True):
      holder = RuntimeDauthCredentials()
      holder.accept(_mqtt_grant('broker-pass', EE_SWARM_KEY_CONTENT_BASE64='swarm', EE_IPFS_API_KEY_BASE64=relay))
      self.assertEqual(holder.r1fs_parameters(), {
        'base64_swarm_key': 'swarm', 'ipfs_api_key_username': 'relay-user', 'ipfs_api_key_password': 'relay-pass',
      })
      holder.accept({'EE_IPFS_API_KEY_BASE64': ':'})
      self.assertEqual(holder.r1fs_parameters(), {
        'base64_swarm_key': '', 'ipfs_api_key_username': '', 'ipfs_api_key_password': '',
      })

  def test_retired_literals_redact_aliases_without_remaining_grants(self):
    """Keep old and decoded values recognizable after repeated rotations.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> TestRuntimeDauthCredentials('test_retired_literals_redact_aliases_without_remaining_grants').run()
    <unittest.result.TestResult run=1 errors=0 failures=0>
    """
    tunnel_key = 'EE_CLOUDFLARE_TOKEN_DAUTH_MANAGER'
    relay_key = base64.b64encode(b'user:private-relay-secret').decode()
    with patch.dict(os.environ, clear=True):
      holder = RuntimeDauthCredentials()
      initial = {tunnel_key: 'private-tunnel-secret', 'EE_SUPERVISOR': True, 'EE_IPFS_API_KEY_BASE64': relay_key}
      holder.accept(initial)
      holder.accept(initial)  # Identical replies must not add another retired generation.
      for generation in range(24):
        holder.accept(_mqtt_grant(f'other-generation-{generation:02d}', EE_SUPERVISOR=False))
      self.assertEqual(holder.snapshot((tunnel_key, 'EE_IPFS_API_KEY_BASE64')), {})
      known = holder.redaction_values()
      self.assertNotIn('private-tunnel-secret', known)  # The redactor holds a fingerprint rather than plaintext.
      aliases = {'UNRELATED': 'local', 'LEGACY': 'prefix-private-tunnel-secret', 'RELAY': 'private-relay-secret'}
      self.assertEqual(child_environment(aliases, extra_values=known), {'UNRELATED': 'local'})
      self.assertEqual(remove_credential_aliases(aliases, known), {'UNRELATED': 'local'})
      self.assertNotIn('private-relay-secret', redact_environment_value(aliases['RELAY'], known))
      self.assertNotIn('private-tunnel-secret', redact_command(['tool', aliases['LEGACY']], {}, known)[1])
      self.assertEqual(redact_environment_value('PRIVATE-RELAY-SECRET', known), '[REDACTED]')
      self.assertEqual(redact_command('prefix-PrIvAtE-TuNnEl-SeCrEt', {}, known), 'prefix-[REDACTED]')
      self.assertEqual(child_environment({'MODE': 'PRIVATE-RELAY-SECRET'}, extra_values=known),
                       {'MODE': 'PRIVATE-RELAY-SECRET'})  # Child environment matching remains literal.

  def test_short_retired_value_preserves_independent_essential_paths(self):
    """Keep ordinary PATH and HOME when a short credential overlaps the path.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> TestRuntimeDauthCredentials('test_short_retired_value_preserves_independent_essential_paths').run()
    <unittest.result.TestResult run=1 errors=0 failures=0>
    """
    paths = {'PATH': '/usr/bin', 'HOME': '/public/bin'}
    with patch.dict(os.environ, clear=True), patch('naeural_core.utils.process_credentials._system_child_path', paths.get):
      holder = RuntimeDauthCredentials()
      holder.accept(_mqtt_grant('bin'))
      holder.accept({})  # A verified role reduction retains no usable password.
      known = holder.redaction_values()
      self.assertEqual(remove_credential_aliases({**paths, 'ALIAS': 'prefix-bin'}, known), paths)
      self.assertEqual(child_environment({**paths, 'ALIAS': 'prefix-bin'}, extra_values=known), paths)
      self.assertEqual(redact_environment_value(paths['HOME'], known, name='HOME'), paths['HOME'])

  def test_concurrent_refresh_masks_prior_values_in_shutdown_log_drains(self):
    """Keep every replaced generation out of final stdout and stderr logs.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> TestRuntimeDauthCredentials('test_concurrent_refresh_masks_prior_values_in_shutdown_log_drains').debug()
    """
    secrets = ('startup-password', 'first-rotation', 'second-rotation')
    with patch.dict(os.environ, clear=True):
      holder = RuntimeDauthCredentials()
      holder.accept(_mqtt_grant(secrets[0]))
      barrier = Barrier(2)

      def refresh(secret):
        barrier.wait(timeout=3)  # Make both replacements contend for the same holder.
        holder.accept(_mqtt_grant(secret))

      with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(refresh, secrets[1:]))
      self.assertIn(holder.get('EE_MQTT'), secrets[1:])
      self.assertNotIn(secrets[0], holder.snapshot(('EE_MQTT',)).values())
      output = 'kept status ' + ' '.join(f'prefix-{value}' for value in secrets)
      stdout = Mock(exited=False)
      stderr = Mock(exited=False)
      for reader in (stdout, stderr):
        reader.stop.return_value = True
        reader.get_next_characters.return_value = output
      component = SimpleNamespace(global_shmem={DAUTH_CREDENTIALS_KEY: holder}, dct_logs_reader={'tunnel': stdout},
                                  dct_err_logs_reader={'tunnel': stderr}, logs=[], err_logs=[], P=Mock(),
                                  on_log_handler=Mock())
      component._read_dauth_output = MethodType(BaseTunnelEnginePlugin._read_dauth_output, component)
      BaseWebAppPlugin._BaseWebAppPlugin__maybe_print_key_logs(component, 'tunnel')
      self.assertTrue(BaseTunnelEnginePlugin._cleanup_tunnel_log_readers(component))
      for record in (str(component.P.call_args_list), str(component.on_log_handler.call_args_list),
                     str(component.logs), str(component.err_logs)):
        self.assertIn('kept status', record)
        for value in secrets:
          self.assertNotIn(value, record)

  def test_separate_app_and_tunnel_drains_keep_streams_redacted(self):
    """Protect mixed-case active, retired and truncated literals in each output stream.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # Status and logger checks exercise the consumers of the live and final drains.
    """
    with patch.dict(os.environ, clear=True):
      holder = RuntimeDauthCredentials()
      holder.accept(_mqtt_grant('Retired-Žsecret'))
      holder.accept(_mqtt_grant('Fresh-Credential'))
      stdout, stderr, tunnel_out, tunnel_err = (Mock(exited=False) for _ in range(4))
      for reader, chunks in (
        (stdout, [b'app out: RETIRED-\xc5', b'\xbdSECRET\nend Fre', b'']),
        (stderr, [b'app error: FresH-', b'CREdential\nend Reti', b'']),
        (tunnel_out, [b'tunnel status: RETI', b'RED-\xc5\xbdsecret\n', b'ordinary status']),
        (tunnel_err, [b'tunnel error: Fresh-', b'Credential\n', b'end FREsh-']),
      ):
        reader.get_next_characters.side_effect = chunks  # Each chunk is observed in a distinct drain.
        reader.stop.return_value = True
      component = SimpleNamespace(global_shmem={DAUTH_CREDENTIALS_KEY: holder},
                                  dct_logs_reader={'start_0': stdout}, dct_err_logs_reader={'start_0': stderr},
                                  cfg_supress_logs_after_interval=None, cfg_debug_web_app=False, logs=[], err_logs=[],
                                  _BaseWebAppPlugin__first_log_displayed=None, P=Mock(), on_log_handler=Mock(),
                                  indent_strings=lambda text, indent: text, time=lambda: 1)
      component._read_dauth_output = MethodType(BaseTunnelEnginePlugin._read_dauth_output, component)
      component._BaseWebAppPlugin__maybe_print_key_logs = MethodType(
        BaseWebAppPlugin._BaseWebAppPlugin__maybe_print_key_logs, component)
      for _ in range(2):
        BaseWebAppPlugin._BaseWebAppPlugin__maybe_print_all_logs(component)
      # Natural EOF flushes a short ambiguous suffix as ordinary output; explicit stop masks a distinctive suffix.
      stdout.exited = True
      BaseWebAppPlugin._BaseWebAppPlugin__maybe_read_and_stop_key_log_readers(component, 'start_0')
      component.dct_logs_reader['tunnel'] = tunnel_out
      component.dct_err_logs_reader['tunnel'] = tunnel_err
      for _ in range(2):
        BaseTunnelEnginePlugin.read_tunnel_logs(component)
      self.assertTrue(BaseTunnelEnginePlugin._cleanup_tunnel_log_readers(component))
      self.assertEqual(''.join(component.logs), '[start_0]: app out: [start_0]: [REDACTED]\nend [start_0]: Fre')
      self.assertEqual(''.join(component.err_logs), '[start_0]: app error: [start_0]: [REDACTED]\nend [start_0]: [REDACTED]')
      web_and_tunnel_status = ''.join(call.args[0] for call in component.on_log_handler.call_args_list)
      self.assertIn('tunnel status: [REDACTED]\nordinary status', web_and_tunnel_status)
      log_text = '\n'.join(call.args[0] for call in component.P.call_args_list)
      self.assertIn('[stderr][tunnel]: end [REDACTED]', log_text)
      for text in (web_and_tunnel_status, log_text):
        for fragment in ('RETIRED-', 'FRESH-', 'RETI', 'ŽSECRET', 'CREDENTIAL'):
          self.assertNotIn(fragment, text.upper())

  def test_overlapping_current_and_retired_literals_survive_separate_drains_and_rotation(self):
    """Keep the overlapping tail of two credentials out of stream diagnostics.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # The stream recognizes an already masked prefix when the retired literal completes.
    """
    with patch.dict(os.environ, clear=True):
      holder = RuntimeDauthCredentials()
      holder.accept(_mqtt_grant('part-shared:older'))
      holder.accept(_mqtt_grant('active-part-shared'))
      reader = Mock(exited=False)
      reader.get_next_characters.side_effect = [b'ready: active-PART-shared', b':older and ', b'healthy\n']
      reader.stop.return_value = True
      component = SimpleNamespace(global_shmem={DAUTH_CREDENTIALS_KEY: holder}, dct_logs_reader={'tunnel': reader},
                                  dct_err_logs_reader={}, P=Mock(), on_log_handler=Mock())
      component._read_dauth_output = MethodType(BaseTunnelEnginePlugin._read_dauth_output, component)
      BaseTunnelEnginePlugin.read_tunnel_logs(component)
      holder.accept(_mqtt_grant('replacement-password'))  # The current value also retires before the second drain.
      BaseTunnelEnginePlugin.read_tunnel_logs(component)
      self.assertTrue(BaseTunnelEnginePlugin._cleanup_tunnel_log_readers(component))
      self.assertEqual(''.join(call.args[0] for call in component.on_log_handler.call_args_list),
                       'ready: [REDACTED] and healthy\n')


class TestServingR1fsCredentials(unittest.TestCase):
  """Exercise the worker bootstrap capability with a disposable R1FS constructor."""

  def test_worker_staging_is_cleared_on_success_and_failure(self):
    """Stage only during start, then consume before entering the child engine.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> TestServingR1fsCredentials('test_worker_staging_is_cleared_on_success_and_failure').run()
    <unittest.result.TestResult run=1 errors=0 failures=0>
    """
    worker = ModelServingProcess.__new__(ModelServingProcess)
    worker.log, worker.r1fs = object(), None
    worker._is_vpn_implementation = Mock(return_value=False)
    params = {'base64_swarm_key': 'synthetic-swarm'}
    provider = Mock(return_value=params)
    worker.start = Mock(side_effect=lambda: self.assertEqual(worker._startup_r1fs_parameters, params))
    worker._start_with_r1fs_credentials(provider)
    self.assertFalse(hasattr(worker, '_startup_r1fs_parameters'))
    worker.start = Mock(side_effect=RuntimeError('spawn failed'))
    with self.assertRaisesRegex(RuntimeError, 'spawn failed'):
      worker._start_with_r1fs_credentials(provider)
    self.assertFalse(hasattr(worker, '_startup_r1fs_parameters'))

    worker._startup_r1fs_parameters = params  # Simulate the worker's distinct deserialized copy.
    with patch('naeural_core.serving.base.base_serving_process.R1FSEngine') as engine:
      self.assertIsNotNone(worker._maybe_init_r1fs_for_startup())
      engine.assert_called_once_with(logger=worker.log, **params)
      self.assertFalse(hasattr(worker, '_startup_r1fs_parameters'))

  def test_vpn_and_exempt_workers_start_without_reading_credentials(self):
    """Skip the provider when the worker does not need R1FS initialization.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> TestServingR1fsCredentials('test_vpn_and_exempt_workers_start_without_reading_credentials').run()
    <unittest.result.TestResult run=1 errors=0 failures=0>
    """
    provider = Mock()
    for mode in ('vpn', 'exempt', 'initialized'):
      with self.subTest(mode=mode):
        worker = ModelServingProcess.__new__(ModelServingProcess)
        worker.start = Mock()
        worker.r1fs = object() if mode == 'initialized' else None
        worker._is_vpn_implementation = Mock(return_value=mode == 'vpn')
        if mode == 'exempt':
          worker._uses_serving_r1fs = Mock(return_value=False)  # An extension can declare another storage backend.
        worker._start_with_r1fs_credentials(provider)
        worker.start.assert_called_once_with()
        self.assertFalse(hasattr(worker, '_startup_r1fs_parameters'))
    provider.assert_not_called()
