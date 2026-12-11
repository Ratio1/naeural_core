"""Regressions for scoped dAuth startup credentials and node rotation."""

import base64
import os
import unittest
from unittest.mock import patch

from naeural_core.config.runtime_dauth_credentials import (
  DAUTH_CREDENTIALS_KEY, RuntimeDauthCredentials, dauth_redaction_values, node_mqtt_parameters,
)
from naeural_core.utils.process_credentials import remove_credential_aliases


class TestRuntimeDauthCredentials(unittest.TestCase):
  """Check credential custody across local bootstrap and new grant generations."""

  def test_refresh_replaces_remote_grants_with_only_optional_git_fallback(self):
    """A fresh worker role clears oracle grants, including locally provisioned fallback."""
    cloudflare_key = 'EE_CLOUDFLARE_TOKEN_DAUTH_MANAGER'
    with patch.dict(os.environ, {'EE_GITVER': 'local-git', 'EE_MQTT': 'local-mqtt', cloudflare_key: 'local-tunnel'}, clear=True):
      holder = RuntimeDauthCredentials()
      self.assertEqual(holder.get(cloudflare_key), 'local-tunnel')
      self.assertFalse(os.environ)  # Only the explicitly provisioned stock inputs were present.
      holder.accept({'EE_SUPERVISOR': True, 'EE_MQTT': 'remote-mqtt', cloudflare_key: 'remote-tunnel'})
      self.assertEqual(holder.snapshot(('EE_MQTT', cloudflare_key)), {
        'EE_MQTT': 'remote-mqtt', cloudflare_key: 'remote-tunnel',
      })
      holder.accept({'EE_SUPERVISOR': False, 'EE_MQTT': None, cloudflare_key: 'unentitled-tunnel'})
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

  def test_r1fs_arguments_are_fresh_and_include_no_other_grants(self):
    """Pass only the swarm key and decoded relay credentials to a serving worker."""
    relay = base64.b64encode(b'relay-user:relay-pass').decode()
    with patch.dict(os.environ, clear=True):
      holder = RuntimeDauthCredentials()
      holder.accept({'EE_MQTT': 'broker-pass', 'EE_SWARM_KEY_CONTENT_BASE64': 'swarm', 'EE_IPFS_API_KEY_BASE64': relay})
      self.assertEqual(holder.r1fs_parameters(), {
        'base64_swarm_key': 'swarm', 'ipfs_api_key_username': 'relay-user', 'ipfs_api_key_password': 'relay-pass',
      })
      holder.accept({'EE_IPFS_API_KEY_BASE64': ':'})
      self.assertEqual(holder.r1fs_parameters(), {
        'base64_swarm_key': '', 'ipfs_api_key_username': '', 'ipfs_api_key_password': '',
      })
