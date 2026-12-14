"""Private inference failures redact request data without changing ordinary diagnostics."""
import queue
import traceback
import unittest

from naeural_core.business.default.web_app.fast_api_web_app import FastApiWebAppPlugin


REQUEST_CONTENT = "synthetic-request-content"


class _FailingWebApp(FastApiWebAppPlugin):
  """Run real dispatch with in-process queues and synthetic endpoints.

  Parameters
  ----------
  instance_id : str
    Instance identifier reported to the dispatcher's legacy adapter.

  Returns
  -------
  _FailingWebApp
    Test plugin with two failing routes and a queue for replies.

  Examples
  --------
  >>> _FailingWebApp("ordinary-web-app").get_instance_id()
  'ordinary-web-app'
  """

  cfg_log_requests = False
  cfg_response_format = "RAW"
  cfg_max_queue_wait = None
  cfg_request_timeout = 30

  def __init__(self, instance_id):
    self.instance_id = instance_id
    self.logged = []
    self._client_queue = queue.Queue()
    self._endpoints = {"work": self.fail, "wait": self.postpone}

  def get_instance_id(self):
    return self.instance_id

  def P(self, message, color=None):
    # Collect failure diagnostics separately from ordinary request lifecycle logs.
    if color == "r":
      self.logged.append(message)

  def get_exception(self):
    return traceback.format_exc()

  def fail(self, input_value):
    # A registered endpoint's own "not found" message must never decide its private HTTP status.
    raise ValueError(f"{input_value} not found")

  def postpone(self, input_value):
    return self.create_postponed_request(self.fail, {"input_value": input_value})


class _ConfiguredWebApp(_FailingWebApp):
  """Select private exception handling through the subclass policy hook.

  Parameters
  ----------
  instance_id : str
    Arbitrary name for the test plugin.

  Returns
  -------
  _ConfiguredWebApp
    Plugin that reads its test policy independently of its name.

  Examples
  --------
  >>> _ConfiguredWebApp("inference-lab")._is_private_inference()
  False
  """

  private_inference = False

  def _is_private_inference(self):
    return self.private_inference


class TestFastApiWebAppPrivateErrorRedaction(unittest.TestCase):

  def _dispatch(self, plugin, route):
    # Exercise the actual continuation record on the postponed route.
    postponed = plugin._process_incoming_request({"id": "r1", "value": (route, REQUEST_CONTENT)})
    if postponed is not None:
      self.assertIsNone(plugin._process_postponed_request(postponed))
    # Confirm the existing request/reply correlation is preserved.
    reply = plugin._client_queue.get_nowait()
    self.assertEqual(reply["id"], "r1")
    return reply["value"]

  def _assert_redacted(self, plugin, route, detail, status_code):
    self.assertEqual(
      self._dispatch(plugin, route),
      {"error": detail, "status_code": status_code, "logged": True},
    )
    self.assertEqual(len(plugin.logged), 1)
    for marker in (route, "input_value", REQUEST_CONTENT, "Traceback", "ValueError"):
      self.assertNotIn(marker, plugin.logged[0])

  def test_generic_class_capability(self):
    self.assertIs(FastApiWebAppPlugin.PRIVATE_INFERENCE_REDACTED_EXCEPTIONS, True)

  def test_default_policy_never_reads_the_instance_identity(self):
    plugin = _FailingWebApp("inference-lab")
    plugin.get_instance_id = lambda: self.fail("Default policy consulted the instance ID.")
    self.assertIs(plugin._is_private_inference(), False)

  def test_opt_in_redacts_incoming_and_postponed_failures(self):
    for route in ("work", "wait"):
      with self.subTest(route=route):
        plugin = _ConfiguredWebApp("inference-lab")
        plugin.private_inference = True
        self._assert_redacted(plugin, route, "Internal server error.", 500)

  def test_private_unknown_endpoint_stays_404(self):
    plugin = _ConfiguredWebApp("inference-lab")
    plugin.private_inference = True
    self._assert_redacted(
      plugin, "synthetic-unregistered-route", "Not found.", 404,
    )

  def test_ordinary_failures_retain_existing_body_status_and_diagnostics(self):
    for plugin_type in (_FailingWebApp, _ConfiguredWebApp):
      for route, status in (("work", 404), ("wait", 500), ("unknown", 404)):
        with self.subTest(plugin_type=plugin_type.__name__, route=route):
          plugin = plugin_type("inference-lab")
          expected = (
            "Endpoint 'unknown' not found in registered endpoints."
            if route == "unknown" else f"{REQUEST_CONTENT} not found"
          )
          self.assertEqual(self._dispatch(plugin, route), {
            "error": expected, "status_code": status, "logged": True,
          })
          [logged] = plugin.logged
          self.assertIn(route, logged)
          self.assertIn("Traceback", logged)
          if route != "unknown":
            self.assertIn("input_value", logged)

  def test_policy_failure_and_non_boolean_return_redact(self):
    def broken_policy():
      raise RuntimeError("synthetic-policy-error")

    for policy in (broken_policy, lambda: None, lambda: 0):
      for route in ("work", "wait"):
        with self.subTest(policy=policy.__name__, route=route):
          plugin = _FailingWebApp("arbitrary-private-lab")
          plugin._is_private_inference = policy
          self._assert_redacted(plugin, route, "Internal server error.", 500)
          self.assertNotIn("synthetic-policy-error", plugin.logged[0])

  def test_private_exceptions_are_never_formatted(self):
    class UnprintableError(ValueError):
      def __str__(self):
        # The private exception path must not ask the exception to render itself.
        raise AssertionError("private exception was formatted")

    def fail(input_value):
      raise UnprintableError(input_value)

    plugin = _ConfiguredWebApp("inference-lab")
    plugin.private_inference = True
    plugin._endpoints["work"] = fail
    self._assert_redacted(plugin, "work", "Internal server error.", 500)
    self.assertNotIn("UnprintableError", plugin.logged[0])


if __name__ == "__main__":
  unittest.main()
