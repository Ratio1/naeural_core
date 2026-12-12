"""Exercise private serving failures and exception-state persistence in isolation."""

import ast
from collections import deque
import json
import os
import pathlib
import re
import traceback
import types
import unittest
from unittest import mock

import numpy as np


_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _source_class(path, name, methods, namespace):
  """Compile an exact bounded set of production methods for isolated tests."""
  source = (_ROOT / path).read_text(encoding='utf-8')
  tree = ast.parse(source)
  original = next(
    node for node in tree.body
    if isinstance(node, ast.ClassDef) and node.name == name
  )
  selected = [
    node for node in original.body
    if isinstance(node, ast.FunctionDef) and node.name in methods
  ]
  missing = set(methods) - {node.name for node in selected}
  if missing:
    raise AssertionError("Production methods missing: {}".format(sorted(missing)))
  original.body = selected
  original.bases = []
  original.keywords = []
  original.decorator_list = []
  exec(
    compile(ast.fix_missing_locations(ast.Module(body=[original], type_ignores=[])), path, 'exec'),
    namespace,
  )
  return namespace[name]


class _ServingLog:
  """Record only the serving side effects asserted by this regression."""

  file_prefix = 'test'

  def __init__(self):
    self.saved = []

  def save_pickle(self, **kwargs):
    self.saved.append(kwargs)
    return '/tmp/ordinary-predict-error.pkl'

  def get_output_folder(self):
    return '/tmp'

  def export_timers_section(self):
    return None

  def show_timers(self, **kwargs):
    return None


class _Comm:
  """Retain child-to-manager envelopes without external IPC."""

  def __init__(self):
    self.messages = []

  def send(self, value):
    self.messages.append(value)


_CT = types.SimpleNamespace(TIMER_PREDICT='predict')
_SHM_DIAG = types.SimpleNamespace(
  start=lambda log: None,
  observe=lambda *args, **kwargs: None,
)
_SERVING_ENV = {
  'ct': _CT,
  'os': os,
  're': re,
  'traceback': traceback,
  'time': lambda: 10,
  'parent_process': lambda: types.SimpleNamespace(is_alive=lambda: True, pid=1),
  'shm_diag': _SHM_DIAG,
}
_Serving = _source_class(
  'serving/base/base_serving_process.py',
  'ModelServingProcess',
  {'_dump_error', '_serving_exception_text', '_send_message', '__loop_predict', 'run'},
  _SERVING_ENV,
)
_Orchestrator = _source_class(
  'main/orchestrator.py',
  'Orchestrator',
  {'_exception_state_metadata', '_main_loop_exception_summary',
   '_private_serving_redaction_active', '_save_exception_main_loop_state'},
  {'np': np, 'deque': deque, 'json': json, 'os': os, 're': re,
   'traceback': traceback},
)
_OrchestratorUtils = _source_class(
  'main/orchestrator_mixins/utils.py',
  '_OrchestratorUtils',
  {'_save_object_tree'},
  {'os': os, 'time': lambda: 10, 'traceback': traceback},
)


def _serving(redacted):
  """Build the exact production-method harness with harmless boundaries."""
  server = _Serving()
  server.cfg_redact_content_logs = redacted
  server.cfg_runs_on_empty_input = False
  server.TRY_PREDICT = True
  server.server_name = 'PRIVATE_MODEL'
  server.predict_server_name = server.server_name
  server._displayed_first_predict_coverage = True
  server._full_debug = False
  server._startup_failure = False
  server._done = False
  server.inprocess = False
  server.name = 'test'
  server.pid = 123
  server.log = _ServingLog()
  server.comm_eng = _Comm()
  server.time = lambda: 10
  server.logged = []
  server.P = lambda message, **kwargs: server.logged.append(str(message))
  server._start_timer = lambda *args: None
  server._stop_timer = lambda *args: None
  server._pick_inference_inputs = lambda inputs, key: {'DATA': inputs, 'EMPTY': False}
  server.cfg_picked_input = 'DATA'
  server._create_logger = lambda: None
  server.create_numpy_shared_memory = lambda: None
  server._setup_config = lambda: None
  server._maybe_init_r1fs_for_startup = lambda: None
  server._ModelServingProcess__startup = lambda: 'ready'
  server._ModelServingProcess__on_init = lambda: None
  server.shutdown = lambda **kwargs: None
  return server


class PrivateServingFailureTests(unittest.TestCase):

  def test_private_failure_redaction_capability_is_explicit(self):
    """Expose a dedicated marker so partial Core builds fail closed."""
    tree = ast.parse(
      (_ROOT / 'serving/base/base_serving_process.py').read_text(encoding='utf-8')
    )
    class_def = next(
      node for node in tree.body
      if isinstance(node, ast.ClassDef) and node.name == 'ModelServingProcess'
    )
    marker = next(
      node for node in class_def.body
      if isinstance(node, ast.Assign)
      and any(isinstance(target, ast.Name)
              and target.id == 'PRIVATE_SERVING_FAILURE_REDACTION'
              for target in node.targets)
    )
    self.assertEqual(ast.literal_eval(marker.value), 1)

  def test_private_prediction_failure_never_dumps_or_exposes_content(self):
    """Keep private prompt and exception sentinels out of disk, logs and IPC."""
    prompt_secret = 'PRIVATE_PROMPT_SENTINEL'
    error_secret = 'PRIVATE_EXCEPTION_SENTINEL'
    server = _serving(redacted=True)
    server._ModelServingProcess__predict = lambda *args, **kwargs: (
      (_ for _ in ()).throw(ValueError(error_secret))
    )
    server._get_message = mock.Mock(
      return_value=('PREDICT', [prompt_secret], server.server_name, 7, 0)
    )

    with mock.patch('builtins.open') as open_file:
      server.run()

    evidence = repr((server.logged, server.comm_eng.messages))
    self.assertNotIn(prompt_secret, evidence)
    self.assertNotIn(error_secret, evidence)
    self.assertIn('RuntimeError', evidence)
    self.assertFalse(server.log.saved)
    open_file.assert_not_called()
    abnormal = [
      message for message in server.comm_eng.messages
      if message['TYPE'] == 'ABNORMAL_EXIT'
    ]
    self.assertEqual(len(abnormal), 1)
    self.assertEqual(abnormal[0]['DATA'], 'Private serving process failed (RuntimeError).')

  def test_ordinary_prediction_failure_retains_existing_dump(self):
    """Leave ordinary serving persistence and diagnostic detail unchanged."""
    prompt_secret = 'ORDINARY_PROMPT_SENTINEL'
    error_secret = 'ORDINARY_EXCEPTION_SENTINEL'
    server = _serving(redacted=False)
    server._ModelServingProcess__predict = lambda *args, **kwargs: (
      (_ for _ in ()).throw(ValueError(error_secret))
    )

    with mock.patch('builtins.open', mock.mock_open()) as open_file:
      with self.assertRaises(ValueError) as raised:
        server._ModelServingProcess__loop_predict([prompt_secret])

    self.assertIn('Dump prepared', str(raised.exception))
    self.assertEqual(server.log.saved[0]['data'], [prompt_secret])
    open_file.assert_called_once()
    written = ''.join(
      call.args[0] for call in open_file().write.call_args_list
    )
    self.assertIn(error_secret, written)

  def test_private_prediction_preserves_process_control_exceptions(self):
    """Do not convert interpreter control into ordinary model failures."""
    server = _serving(redacted=True)
    for exception in (KeyboardInterrupt(), SystemExit(2)):
      with self.subTest(exception=type(exception).__name__):
        server._ModelServingProcess__predict = lambda *args, **kwargs: (
          (_ for _ in ()).throw(exception)
        )
        with self.assertRaises(type(exception)):
          server._ModelServingProcess__loop_predict(['safe'])


class MainLoopExceptionStateTests(unittest.TestCase):

  def test_private_profile_suppresses_object_tree_inspection(self):
    """Never walk or write live objects while private serving is active."""
    utility = _OrchestratorUtils()
    utility._private_serving_redaction_active = lambda: True
    utility.P = mock.Mock()
    utility.log = types.SimpleNamespace(get_obj_size=mock.Mock())
    with mock.patch('builtins.open') as open_file:
      utility._save_object_tree(fn='unsafe.txt', save_top_only=False)
    utility.log.get_obj_size.assert_not_called()
    open_file.assert_not_called()
    self.assertIn('omitted', utility.P.call_args.args[0])

  def test_private_profile_check_fails_closed_on_manager_error(self):
    """Treat an unreadable serving profile as private for diagnostics."""
    orchestrator = _Orchestrator()
    orchestrator._serving_manager = types.SimpleNamespace(
      private_content_redaction_active=mock.Mock(side_effect=RuntimeError('unsafe'))
    )
    self.assertTrue(orchestrator._private_serving_redaction_active())

  def test_exception_summary_omits_message_and_source_text(self):
    """Keep code locations but not prompt-bearing exception details."""
    secret = 'MAIN_LOOP_EXCEPTION_SENTINEL'
    orchestrator = _Orchestrator()
    orchestrator._Orchestrator__loop_stage = '6.serve.predict'
    try:
      raise RuntimeError(secret)
    except RuntimeError as exc:
      summary = orchestrator._main_loop_exception_summary(exc)
    self.assertNotIn(secret, repr(summary))
    self.assertEqual(summary['type'], 'RuntimeError')
    self.assertEqual(summary['stage'], '6.serve.predict')
    self.assertTrue(summary['frames'])

  def test_runtime_content_is_metadata_only_in_exception_pickle(self):
    """Retain bounded operational shape while excluding values and keys."""
    secret = 'MAIN_LOOP_PRIVATE_SENTINEL'
    saved = []
    logger = types.SimpleNamespace(
      now_str=lambda: 'test-time',
      save_pickle_to_output=lambda **kwargs: saved.append(kwargs),
      get_output_folder=lambda: '/tmp',
    )
    orchestrator = _Orchestrator()
    orchestrator.log = logger
    private = {
      secret: {
        'prompt': secret,
        'image': np.zeros((2, 3, 4), dtype=np.uint8),
      },
    }
    config = {'PIPELINE': {'PLUGINS': [{'CONFIG': 'already-redacted'}]}}

    output = mock.mock_open()
    with mock.patch('builtins.open', output):
      orchestrator._save_exception_main_loop_state(
        'unsafe traceback ' + secret,
        exception_summary={
          'type': 'RuntimeError',
          'stage': 'serve.predict',
          'frames': [{'file': 'worker.py', 'line': 12,
                      'function': 'predict'}],
        },
        dct_servers_inputs=private,
        dct_servers_outputs=[secret],
        dct_business_inputs={'email': secret},
        payloads=[{'body': secret}],
        captures_data_metadata={'capture': secret},
        dct_config_streams=config,
      )

    self.assertEqual(len(saved), 1)
    state = saved[0]['data']
    self.assertNotIn(secret, repr(state))
    self.assertNotIn(secret, ''.join(
      call.args[0] for call in output().write.call_args_list
    ))
    self.assertEqual(state['dct_config_streams'], config)
    serving = state['dct_servers_inputs']
    self.assertEqual((serving['type'], serving['count']), ('dict', 1))
    image = serving['items'][0]['value']['items'][1]['value']
    self.assertEqual(image, {
      'type': 'ndarray', 'shape': (2, 3, 4), 'dtype': 'uint8',
    })


if __name__ == '__main__':
  unittest.main()
