"""Private inference failures redact request data without changing ordinary diagnostics."""
import ast
import inspect
import pathlib
import textwrap
import unittest

from naeural_core.utils.fastapi_utils import PostponedRequest


FASTAPI_WEBAPP_PATH = pathlib.Path(__file__).resolve().parents[1] / "default" / "web_app" / "fast_api_web_app.py"
HARNESS_METHODS = (
  "get_postponed_dict",
  "parse_postponed_dict",
  "_process_incoming_request",
  "_process_postponed_request",
)


def _build_harness_cls():
  """Compile only the request-dispatch contract under test."""
  source = FASTAPI_WEBAPP_PATH.read_text(encoding="utf-8")
  class_def = next(
    node for node in ast.parse(source).body
    if isinstance(node, ast.ClassDef) and node.name == "FastApiWebAppPlugin"
  )
  methods = {
    node.name: ast.get_source_segment(source, node)
    for node in class_def.body
    if isinstance(node, ast.FunctionDef) and node.name in HARNESS_METHODS
  }
  class_source = "class Harness:\n" + "\n\n".join(
    textwrap.indent(methods[name], "  ") for name in HARNESS_METHODS
  )
  class_source += (
    "\n\n  def _reject_expired_request(self, request, method):\n"
    "    return False\n"
    "\n\n  def __fastapi_handle_response(self, id, value, profile, method):\n"
    "    self.responses.append((id, value))\n"
  )
  namespace = {}
  exec(
    class_source,
    {"inspect": inspect, "PostponedRequest": PostponedRequest},
    namespace,
  )
  return namespace["Harness"]


class TestFastApiWebAppPrivateErrorRedaction(unittest.TestCase):

  def setUp(self):
    self.plugin = _build_harness_cls()()
    self.plugin.cfg_log_requests = False
    self.plugin._current_request_client_ip = None
    self.plugin.responses = []
    self.plugin.logged = []
    self.plugin.P = lambda message, *args, **kwargs: self.plugin.logged.append(str(message))
    self.plugin.get_exception = lambda: "trace:SENTINEL_EXCEPTION_SECRET"
    self.plugin._endpoints = {}

  def _run_incoming_failure(self, instance_id):
    self.plugin.get_instance_id = lambda: instance_id

    def endpoint(secret_arg):
      raise RuntimeError(f"failure:{secret_arg}")

    self.plugin._endpoints = {"work": endpoint}
    self.plugin._process_incoming_request({
      "id": "r1",
      "value": ("work", {"secret_arg": "SENTINEL_REQUEST_SECRET"}),
    })
    return "\n".join(self.plugin.logged)

  def _run_postponed_failure(self, instance_id):
    self.plugin.get_instance_id = lambda: instance_id

    def solver(secret_arg):
      raise RuntimeError(f"failure:{secret_arg}")

    request = self.plugin.get_postponed_dict(
      request_id="r2",
      request_value=PostponedRequest(
        solver_method=solver,
        method_kwargs={"secret_arg": "SENTINEL_POSTPONED_SECRET"},
      ),
      endpoint_name="later",
    )
    self.plugin._process_postponed_request(request)
    return "\n".join(self.plugin.logged)

  def test_private_instance_logs_only_bounded_exception_type(self):
    for runner in (self._run_incoming_failure, self._run_postponed_failure):
      with self.subTest(runner=runner.__name__):
        self.plugin.logged.clear()
        logged = runner("phishops-email-drafts")
        self.assertIn("RuntimeError", logged)
        self.assertNotIn("SENTINEL_REQUEST_SECRET", logged)
        self.assertNotIn("SENTINEL_POSTPONED_SECRET", logged)
        self.assertNotIn("SENTINEL_EXCEPTION_SECRET", logged)
        self.assertNotIn("secret_arg", logged)

  def test_other_instances_retain_existing_diagnostic_detail(self):
    incoming = self._run_incoming_failure("ordinary-web-app")
    self.assertIn("secret_arg", incoming)
    self.assertIn("SENTINEL_EXCEPTION_SECRET", incoming)

    self.plugin.logged.clear()
    postponed = self._run_postponed_failure("ordinary-web-app")
    self.assertIn("secret_arg", postponed)
    self.assertIn("SENTINEL_EXCEPTION_SECRET", postponed)


if __name__ == "__main__":
  unittest.main()
