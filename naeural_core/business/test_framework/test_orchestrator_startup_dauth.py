"""Start-up dAuth: rounds of requests until dAuth answers, gives up, the time limit passes or a stop is asked."""
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from naeural_core import Logger, constants as ct
from naeural_core.config.runtime_dauth_credentials import DAUTH_CREDENTIALS_KEY, RuntimeDauthCredentials, node_mqtt_parameters
from naeural_core.main import orchestrator as orchestrator_module
from naeural_core.main.orchestrator import Orchestrator
from ratio1.comm.mqtt_wrapper import MQTTWrapper


class _Dauth:
  """Stands for the blockchain manager: hands out the given answers, one per round, and records each call."""

  def __init__(self, answers, on_call=None):
    self.answers = list(answers)
    self.on_call = on_call
    self.max_tries = []
    self.environment_exports = []
    self.eth_address = "0xnode"
    # What the blockchain manager says after a request when the answer did not report the node key as revoked.
    self.dauth_revoked_by = None

  def pending_node_key_announcement(self):
    """No new-key announcement waits for dAuth in these tests, so a round sends only the dAuth request."""
    return None

  def dauth_autocomplete(self, max_tries, **kwargs):  # pylint: disable=unused-argument
    self.max_tries.append(max_tries)
    self.environment_exports.append(kwargs.get('add_env'))
    if self.on_call is not None:
      self.on_call()
    return self.answers.pop(0)


class TestStartupDauth(unittest.TestCase):

  def _run(self, answers, on_call=None, stop_before=False, holder=None):
    eng = Orchestrator.__new__(Orchestrator)  # the method needs only the fields set here
    eng.config_data = {ct.CONFIG_STARTUP_v2.K_EE_ID: "node-1"}
    eng._Orchestrator__evm_network = "mainnet"
    eng._return_code = ct.CODE_SHUTDOWN if stop_before else None
    if holder is not None:
      eng._app_shmem = {DAUTH_CREDENTIALS_KEY: holder}  # The entry point attaches the holder before requesting dAuth.
    eng._blockchain_manager = _Dauth(answers, on_call=(lambda: on_call(eng)) if on_call else None)
    lines, reloads = [], []
    eng.P = lambda msg, **kwargs: lines.append(msg)
    eng.log = SimpleNamespace(reload_config=lambda: reloads.append(1))
    # No 16-29 s pause between rounds in a test.
    with mock.patch.object(orchestrator_module, "sleep", lambda _seconds: None):
      eng._check_and_complete_environment_variables()
    warned = any("could not retrieve dAuth" in line for line in lines)
    return eng._blockchain_manager.max_tries, warned, len(reloads)

  def test_five_tries_in_the_first_round_and_two_in_each_later_one(self):
    # Two tries per later round: one failure that is not "busy" is retried at once instead of ending dAuth.
    max_tries, warned, reloads = self._run([{}, {}, {"EE_SUPERVISOR": "false"}])
    self.assertEqual(max_tries, [5, 2, 2])
    self.assertEqual((warned, reloads), (False, 1))

  def test_a_later_round_that_ends_on_none_is_reported(self):
    # None after a busy round: dAuth gave up on a failure that is not "busy"; the node runs on its local environment.
    max_tries, warned, reloads = self._run([{}, None])
    self.assertEqual(max_tries, [5, 2])
    self.assertEqual((warned, reloads), (True, 0))

  def test_none_in_the_first_round_is_not_reported_on_a_vpn_deployment_or_a_seed_node(self):
    """A VPN deployment and a seed node get None in the first round from the SDK without sending a request:
    nothing went wrong, so no warning at every start."""
    # Such a node: it keeps its allowed senders across restarts and asks no dAuth.
    with mock.patch.object(orchestrator_module, "node_keeps_authorized_addrs", lambda: True):
      # One round, ending on None.
      max_tries, warned, reloads = self._run([None])
    # One round of five tries.
    self.assertEqual(max_tries, [5])
    # No warning and no config reload.
    self.assertEqual((warned, reloads), (False, 0))

  def test_none_in_the_first_round_is_reported_on_a_node_that_asks_dauth(self):
    """A node that asks dAuth and whose first round ends on None (no oracle reachable, or a failure that is not
    "busy" on the last try) runs on its local environment with no allowed senders from dAuth, and is warned;
    before, only a None after an earlier round was."""
    # A worker: it asks dAuth at every start.
    with mock.patch.object(orchestrator_module, "node_keeps_authorized_addrs", lambda: False):
      # One round, ending on None.
      max_tries, warned, reloads = self._run([None])
    # One round of five tries.
    self.assertEqual(max_tries, [5])
    # The warning, and no config reload.
    self.assertEqual((warned, reloads), (True, 0))

  def test_a_stop_request_ends_the_wait_after_the_round_in_progress(self):
    # SIGTERM during start-up calls request_stop(); no new round starts after it.
    max_tries, warned, reloads = self._run([{}, {}, {"EE_SUPERVISOR": "false"}], on_call=Orchestrator.request_stop)
    self.assertEqual(max_tries, [5])
    self.assertEqual((warned, reloads), (True, 0))

  def test_a_revoked_key_answer_switches_the_key_once_and_the_next_round_asks_again(self):
    # Round 1: the oracle reports the key as revoked and grants nothing. The node switches key, and round 2,
    # a later round with two tries, asks with the new key and gets its variables.
    rounds = []

    def revoked_in_the_first_round(eng):
      eng._blockchain_manager.dauth_revoked_by = None if rounds else "0xoracle"
      rounds.append(1)

    with mock.patch.object(Orchestrator, "_rotate_revoked_node_key") as rotate:
      max_tries, warned, reloads = self._run([{}, {"EE_SUPERVISOR": "false"}], on_call=revoked_in_the_first_round)
    self.assertEqual(rotate.call_count, 1)
    self.assertEqual(max_tries, [5, 2])
    self.assertEqual((warned, reloads), (False, 1))

  def test_broker_grants_follow_an_accepted_identity_through_startup(self):
    """Keep credentials after a transient fault, and clear them on verified revocation.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # The fixture simulates a failed request immediately after a verified revocation.
    """
    with mock.patch.dict("os.environ", {}, clear=True):
      holder = RuntimeDauthCredentials()
      initial = {"EE_MQTT": "synthetic-old", "EE_MQTT_HOST": "broker", "EE_MQTT_PORT": 8883, "EE_MQTT_USER": "client"}
      holder.accept(initial)
      rounds = []
      def revoke_only_on_first_call(eng):
        eng._blockchain_manager.dauth_revoked_by = "0xoracle" if not rounds else None
        rounds.append(1)  # Simulate the blockchain engine clearing the verdict for a separate attempt.
      with mock.patch.object(orchestrator_module, "node_keeps_authorized_addrs", return_value=False):
        self._run([None], holder=holder)
      self.assertEqual(holder.get("EE_MQTT"), "synthetic-old")
      with mock.patch.object(Orchestrator, "_rotate_revoked_node_key") as rotate:
        max_tries, warned, reloads = self._run([initial, None], holder=holder, on_call=revoke_only_on_first_call)
      rotate.assert_called_once()
      self.assertEqual((max_tries, warned, reloads), ([5, 2], True, 0))
      self.assertIsNone(holder.get("EE_MQTT"))

  def test_incomplete_assignment_leaves_broker_usable_until_signed_default_port_refresh(self):
    """Reject malformed signed assignments before applying the next verified profile.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # A local fixture checks the startup retry, stock config references and worker demotion.
    """
    tunnel_key = 'EE_CLOUDFLARE_TOKEN_DAUTH_MANAGER'
    original = {'EE_MQTT_HOST': 'original-broker', 'EE_MQTT_PORT': '9883', 'EE_MQTT_USER': 'original-worker',
                'EE_MQTT_CERT': 'original-ca.pem', 'EE_SUPERVISOR': 'true'}
    assigned = {'EE_MQTT_HOST': 'assigned-broker', 'EE_MQTT_USER': 'assigned-worker', 'EE_MQTT': 'assigned-password',
                'EE_MQTT_HOSTS': ['assigned-broker', 'backup-broker'], 'EE_MQTT_CERT': '', 'EE_SUPERVISOR': False,
                'EE_TEST_OPERATING_SETTING': {'enabled': True}}
    incomplete = {**assigned, 'EE_MQTT_HOST': None, 'EE_MQTT_CERT': 'incoming-ca.pem'}
    invalid_port = {**assigned, 'EE_MQTT_PORT': 'not-a-port'}
    with mock.patch.dict(os.environ, original, clear=True):
      holder = RuntimeDauthCredentials()
      holder.accept({**original, 'EE_MQTT': 'original-password', 'EE_SUPERVISOR': True, tunnel_key: 'original-tunnel'})
      self.assertEqual(holder.get(tunnel_key), 'original-tunnel')

      def during_request(eng):
        self.assertFalse(eng.blockchain_manager.environment_exports[-1])  # Core is responsible for env installation.
        if len(eng.blockchain_manager.max_tries) > 1:
          self.assertEqual(os.environ['EE_MQTT_HOST'], original['EE_MQTT_HOST'])
          self.assertEqual(os.environ['EE_MQTT_PORT'], original['EE_MQTT_PORT'])
          self.assertEqual(os.environ['EE_MQTT_CERT'], original['EE_MQTT_CERT'])
          self.assertEqual(os.environ['EE_SUPERVISOR'], 'false')  # The signed worker role takes effect anyway.
          self.assertNotIn('EE_TEST_OPERATING_SETTING', os.environ)
          self.assertEqual(holder.get('EE_MQTT'), 'original-password')
          self.assertIsNone(holder.get(tunnel_key))

      max_tries, warned, reloads = self._run([incomplete, invalid_port, {**assigned, 'EE_MQTT_PORT': None}],
                                            holder=holder, on_call=during_request)
      self.assertEqual((max_tries, warned, reloads), ([5, 2, 2], False, 1))
      self.assertEqual(os.environ['EE_MQTT_PORT'], '8883')
      self.assertEqual(os.environ['EE_TEST_OPERATING_SETTING'], '{"enabled": true}')
      self.assertNotIn('EE_MQTT', os.environ)
      params = {'HOST': '$EE_MQTT_HOST', 'USER': '$EE_MQTT_USER', 'PORT': '$EE_MQTT_PORT', 'PASS': '$EE_MQTT'}
      Logger.replace_secrets(params, allow_missing=False, deferred_env_keys={'EE_MQTT'})  # Same strict stock replacement.
      shmem = {DAUTH_CREDENTIALS_KEY: holder}
      self.assertEqual(node_mqtt_parameters(shmem, params)['PASS'], 'assigned-password')
      self.assertEqual(node_mqtt_parameters(shmem, params)['HOSTS'], assigned['EE_MQTT_HOSTS'])
      with self.assertRaisesRegex(ValueError, 'unavailable for this broker'):
        node_mqtt_parameters(shmem, {**params, 'HOST': original['EE_MQTT_HOST']})

  def test_a_stop_requested_before_the_first_round_sends_no_request(self):
    max_tries, warned, reloads = self._run([{"EE_SUPERVISOR": "false"}], stop_before=True)
    self.assertEqual(max_tries, [])
    self.assertEqual((warned, reloads), (True, 0))


  def test_node_mqtt_login_renews_without_applying_settings(self):
    """Verify that startup registers a bounded and scoped renewal callback.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # A replacement login must leave the startup broker profile untouched.
    """
    username = "0xai_" + "aZ-_" * 11
    key = "EE_MQTT_JWT_KEY"
    startup = {"EE_MQTT": "initial", "EE_MQTT_USER": username, "EE_MQTT_HOST": "broker", "EE_MQTT_PORT": 8883,
               "EE_MQTT_HOSTS": ["alternate"], "EE_MQTT_SECURED": True, "EE_SUPERVISOR": True, key: "synthetic-key"}
    refused = {"EE_MQTT": "different", "EE_MQTT_USER": "another"}
    refreshed = {**startup, "EE_MQTT": "candidate", "EE_MQTT_HOST": "different-broker", "EE_SUPERVISOR": False}
    with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
      MQTTWrapper, "register_node_login", create=True,
    ) as register:
      holder = RuntimeDauthCredentials()
      engines = []

      def record_engine(engine):
        """Bind the test blockchain identity and capture the runtime.

        Parameters
        ----------
        engine : Orchestrator
          Orchestrator executing the regular startup path.

        Returns
        -------
        None

        Examples
        --------
        >>> # The node identity must match the granted MQTT account.
        """
        engine.blockchain_manager.address = username
        engines.append(engine)

      self._run([startup], on_call=record_engine, holder=holder)
      granted_user, token, source, hosts, port, tls = register.call_args.args
      self.assertEqual((granted_user, token, hosts, port, tls), (username, "initial", ["broker", "alternate"], 8883, True))
      self.assertEqual(holder.get(key), "synthetic-key")  # The eligible issuer reads only its private grant.
      self.assertNotIn(key, os.environ)
      self.assertNotIn("EE_MQTT", os.environ)
      requests = engines[0].blockchain_manager
      self.assertIs(register.call_args.kwargs["owner_engine"], requests)
      sdk_grant = register.call_args.kwargs["broker_grant"]
      self.assertEqual(sdk_grant["EE_MQTT"], "initial")
      self.assertNotIn(key, sdk_grant)  # Only broker settings reach the node-owned SDK path.
      requests.dauth_autocomplete = mock.Mock(side_effect=[refused, refreshed, None])
      original_env = dict(os.environ)  # Renewal should not apply any other settings, even on an accepted MQTT reply.
      self.assertIsNone(source())
      self.assertEqual(source(), "candidate")
      self.assertIsNone(source())
      expected = mock.call(add_env=False, max_tries=1, request_timeout=(10, 60), mqtt_renewal=True, sender_alias="node-1")
      self.assertEqual(requests.dauth_autocomplete.call_args_list, [expected] * 3)
      self.assertEqual(dict(os.environ), original_env)
      self.assertEqual(holder.get("EE_MQTT"), "initial")

  def test_node_mqtt_login_uses_shared_sdk_renewal_helper(self):
    """Keep the SDK's verified renewal result and preserve startup scope.

    The callback carries safe failure information to the login slot, which owns retries
    and logging. Bootstrap settings never come from the renewal result.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # A network failure reaches the SDK slot without a fallback HTTP request.
    """
    username = "0xai_" + "aZ-_" * 11
    bootstrap = {"EE_MQTT_USER": username, "EE_MQTT_HOST": "broker", "EE_MQTT_PORT": 8883,
                 "EE_MQTT_HOSTS": ["alternate"], "EE_MQTT_SECURED": True}
    renewed = ({"EE_MQTT_USER": username, "EE_MQTT": "candidate"}, None)
    refused = (None, "no_usable_grant")
    engine = SimpleNamespace(_request_mqtt_login=mock.Mock(side_effect=[refused, renewed]),
                             dauth_autocomplete=mock.Mock(side_effect=AssertionError("legacy request used")))
    orchestrator = SimpleNamespace(e2_address=username, blockchain_manager=engine, cfg_eeid="node-1")
    register = mock.Mock()
    Orchestrator._register_node_mqtt_login(orchestrator, register, bootstrap, "initial")
    granted_user, token, source, hosts, port, tls = register.call_args.args
    # Maintain the accepted broker assignment and use the exact owning engine for SDK reuse.
    self.assertEqual((granted_user, token, hosts, port, tls), (username, "initial", ["broker", "alternate"], 8883, True))
    self.assertIs(register.call_args.kwargs["owner_engine"], engine)
    self.assertEqual(register.call_args.kwargs["broker_grant"], {**bootstrap, "EE_MQTT": "initial"})
    self.assertIs(source(), refused)
    self.assertIs(source(), renewed)
    self.assertEqual(engine._request_mqtt_login.call_args_list, [mock.call(sender_alias="node-1")] * 2)
    engine.dauth_autocomplete.assert_not_called()


class TestStartupDauthBackoff(unittest.TestCase):
  """The pause after a round that brought no variables grows from round to round, and a stop request ends it."""

  def _run(self, answers, stop_after_slices=None, random_part=5, moving_clock=False):
    """
    Run the start-up dAuth rounds with the given answers and record the pause after each round.

    Parameters
    ----------
    answers : list
      What ``dauth_autocomplete`` returns, one per round: ``{}`` for no variables (a busy oracle or a refusal).
    stop_after_slices : int, optional
      Ask the node to stop once this many seconds of pause have been slept. Default None: no stop.
    random_part : int, optional
      The random part of every pause, in seconds; the first pause is 15 s plus this. Default 5.
    moving_clock : bool, optional
      Replace the module's clock with one that every slept second moves, so the 900 s time limit is reached
      in the test. Default False: the real clock, on which the whole run takes no time.

    Returns
    -------
    tuple
      ``(pauses, lines)``: the seconds slept after each round that was followed by a pause, and the lines logged.
    """
    # The method needs only the fields set here.
    eng = Orchestrator.__new__(Orchestrator)
    # The node's name, sent with the request.
    eng.config_data = {ct.CONFIG_STARTUP_v2.K_EE_ID: "node-1"}
    # The network name of the first log line.
    eng._Orchestrator__evm_network = "mainnet"
    # No stop requested yet.
    eng._return_code = None
    # The seconds slept since the last request, and the pauses of the finished rounds.
    slept, pauses = [], []
    # Each request closes the pause that preceded it.
    eng._blockchain_manager = _Dauth(answers, on_call=lambda: pauses.append(sum(slept)) or slept.clear())
    # The lines the method logs.
    lines = []
    # Record each line.
    eng.P = lambda msg, **kwargs: lines.append(msg)
    # The config reload after a granted answer is not read here.
    eng.log = SimpleNamespace(reload_config=lambda: None)

    def fake_sleep(seconds):
      """
      Record a sleep instead of waiting, and ask for the stop when the test wants one.

      Parameters
      ----------
      seconds : int or float
        The length of the sleep.

      Returns
      -------
      None
      """
      # One more piece of the current pause.
      slept.append(seconds)
      # The moving clock advances by the time slept.
      clock[0] += seconds
      if stop_after_slices is not None and len(slept) == stop_after_slices:
        # What the SIGTERM handler calls.
        eng.request_stop()

    # The moving clock: only sleeping moves it, a round takes no time on it.
    clock = [1_000_000.0]
    # The module's clock: the real one, or the moving one.
    module_time = (lambda: clock[0]) if moving_clock else orchestrator_module.time
    # That clock, no real waiting, and the random part of every pause fixed: with 5 s the first pause is 15 + 5 = 20 s.
    with mock.patch.object(orchestrator_module, "time", module_time), \
         mock.patch.object(orchestrator_module, "sleep", fake_sleep), \
         mock.patch.object(orchestrator_module.np.random, "randint", lambda low, high: random_part):
      # The start-up dAuth rounds, with these three names replaced.
      eng._check_and_complete_environment_variables()
    # The pause after the last round, when one was slept and no request followed it.
    pauses.append(sum(slept))
    # The first entry is the time before the first request, always 0: dropped.
    return pauses[1:], lines

  def test_the_pause_doubles_after_each_empty_round_up_to_300_seconds(self):
    """Six rounds without variables are followed by pauses of 20, 40, 80, 160, 300 and 300 s, not six of 20 s."""
    # Six empty answers, then the variables.
    pauses, lines = self._run([{}] * 6 + [{"EE_SUPERVISOR": "false"}])
    # Doubling from the first pause, capped at 300 s; the last entry is 0, as nothing follows the granted round.
    self.assertEqual(pauses, [20, 40, 80, 160, 300, 300, 0])
    # Each retry line says when the next request comes.
    self.assertIn("next try in 160s", [line for line in lines if "Retrying dAuth" in line][3])

  def test_the_pause_in_progress_ends_at_the_time_limit(self):
    """With no variables in any round, the wait ends at the 900 s limit: the sixth pause is cut from 300 s to 165 s."""
    # Empty answers for more rounds than can be made; first pause 15 + 14 = 29 s, on a clock that sleeping moves.
    pauses, lines = self._run([{}] * 10, random_part=14, moving_clock=True)
    # Rounds at 0, 29, 87, 203, 435 and 735 s; the pause after the sixth round ends at 900 s, not at 1035 s.
    self.assertEqual(pauses, [29, 58, 116, 232, 300, 165])
    # No seventh round was made at the limit, and the node says that it goes on without dAuth variables.
    self.assertTrue(any("could not retrieve dAuth (6 rounds in 900.0s" in line for line in lines))

  def test_a_stop_request_ends_the_pause_in_progress(self):
    """A stop asked 3 s into a 20 s pause ends the pause there, and no further request is sent."""
    # Answers for three rounds; only the first is asked.
    pauses, lines = self._run([{}, {}, {"EE_SUPERVISOR": "false"}], stop_after_slices=3)
    # One pause, cut at the third second.
    self.assertEqual(pauses, [3])
    # The node goes on without dAuth variables and says so.
    self.assertTrue(any("could not retrieve dAuth" in line for line in lines))


if __name__ == "__main__":
  unittest.main()
