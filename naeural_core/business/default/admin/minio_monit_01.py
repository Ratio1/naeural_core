"""Report MinIO's stored usage snapshot from one explicitly selected supervisor."""
import json
import re
from datetime import datetime, timezone
from time import monotonic

import urllib3

from naeural_core import constants as ct
from naeural_core.business.base import BasePluginExecutor
from naeural_core.config.runtime_dauth_credentials import get_node_local_credential

__VER__ = '0.2.3'

_CONFIG = {
  **BasePluginExecutor.CONFIG,
  'ALLOW_EMPTY_INPUTS': True,
  'PROCESS_DELAY': 30,
  'MIN_TIME_BETWEEN_PAYLOADS': 300,
  'MINIO_MAX_AGE_SECONDS': 86400,
  'ALERT_DATA_COUNT': 1,
  'ALERT_RAISE_VALUE': 0.8,
  'ALERT_LOWER_VALUE': 0.75,
  'ALERT_MODE': 'min',
  'MINIO_QUOTA_ALERTS': False,  # legacy templates may supply an unverified quota
  'MAX_SERVER_QUOTA': None,
  'QUOTA_UNIT': ct.FILE_SIZE_UNIT.GB,
}


class _UsagePool(urllib3.PoolManager):
  """Keep a single signed request on the configured origin across urllib3 versions."""

  def urlopen(self, method, url, **kwargs):
    """Forbid redirects, retries and partial responses from the admin endpoint."""
    response = super().urlopen(method, url, redirect=False, retries=False, **kwargs)
    if response.status != 200:
      raise ValueError('MinIO usage request failed')
    return response


def _count(value):
  """Reject absent, fractional, negative and boolean counters. Zero is valid."""
  if type(value) is not int or value < 0:
    raise ValueError('Invalid usage counter')
  return value


class MinioMonit01Plugin(BasePluginExecutor):
  """Read aggregate usage only. Never fall back to listing buckets or objects."""

  CONFIG = _CONFIG
  _quota_sample = False

  def on_init(self):
    """Wait a full interval even on restart to avoid crash-loop request bursts."""
    self._next_poll = monotonic() + 300
    self._last_source = 0

  def alerter_status_changed(self, alerter='default'):
    """Suppress email/SMS staging if the last quota transition is still latched."""
    return self._quota_sample and super().alerter_status_changed(alerter)

  def alerter_is_new_alert(self, alerter='default'):
    """Keep pause, resume and health payloads from repeating the last raise."""
    return self._quota_sample and super().alerter_is_new_alert(alerter)

  def alerter_is_new_lower(self, alerter='default'):
    """Expose the matching clear only on the payload that observed it."""
    return self._quota_sample and super().alerter_is_new_lower(alerter)

  def _usage(self, data):
    """Validate a complete UTC snapshot before publishing any counters.

    Returns
    -------
    tuple
      Source timestamp in nanoseconds, total bytes and legacy bucket map.
      MinIO uses RFC3339Nano, so retain sub-microsecond ordering.
    """
    stamp, fraction = re.fullmatch(
      r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?Z', data['lastUpdate']
    ).groups()
    seconds = datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc).timestamp()
    source = int(seconds) * 10**9 + int((fraction or '').ljust(9, '0'))

    buckets = {}
    total = objects = 0
    for name, info in data['bucketsUsageInfo'].items():
      if not name.strip():
        raise ValueError('Missing bucket name')
      size = _count(info['size'])
      count = _count(info['objectsCount'])
      total += size
      objects += count
      buckets[name] = {
        'size': size, 'objects': count, 'minio_errors': 0,
        'size_h': f'{self.convert_size(size, self.cfg_quota_unit):,.2f} {self.cfg_quota_unit}',
      }
    if (len(buckets) != _count(data['bucketsCount']) or total != _count(data['objectsTotalSize'])
        or objects != _count(data['objectsCount'])):
      raise ValueError('Incomplete usage')
    return source, total, buckets

  def _process(self):
    """Poll at most once per interval, including unsupported SDKs and failures."""
    if not self.is_supervisor_node or monotonic() < self._next_poll:
      return
    env = self.os_environ
    reporter = env.get('EE_MINIO_MONITOR_REPORTER')
    if not reporter or reporter != self.ee_id:
      return

    # Reserve the slot before I/O. Only dedicated DataUsageInfo credentials are used.
    self._next_poll = monotonic() + max(300, self.cfg_min_time_between_payloads)
    poll = self.time()
    measurement = None
    status = 'MinIO usage unavailable'
    try:
      from minio.credentials import StaticProvider
      from minio.minioadmin import MinioAdmin

      shmem = getattr(self, 'global_shmem', None)
      access = get_node_local_credential(shmem, 'EE_MINIO_MONITOR_ACCESS_KEY', environment=env)
      secret = get_node_local_credential(shmem, 'EE_MINIO_MONITOR_SECRET_KEY', environment=env)
      if access is None or secret is None:
        raise ValueError('MinIO usage credentials missing')
      if access == get_node_local_credential(shmem, 'EE_MINIO_ACCESS_KEY', environment=env):
        raise ValueError('Dedicated usage credentials required')
      client = MinioAdmin(
        endpoint=env['EE_MINIO_MONITOR_ENDPOINT'],
        credentials=StaticProvider(access, secret),
        secure=True, cert_check=True,
        http_client=_UsagePool(
          cert_reqs='CERT_REQUIRED', timeout=urllib3.Timeout(connect=3, read=5),
        ),
      )
      raw = client.get_data_usage_info()
      status = 'Invalid MinIO usage'
      data = json.loads(raw)
      source, total, buckets = self._usage(data)
      measurement = data['lastUpdate']
      # MinIO can serve an older backup snapshot after recovery. Keep the high
      # water mark across plugin restarts without persisting credentials or totals.
      status = 'MinIO measurement cache unavailable'
      cached = _count(self.cacheapi_load_json(default={}).get('source_ns', 0))
      self._last_source = max(self._last_source, cached)
      if source < self._last_source or not 0 <= self.time() - source / 10**9 <= self.cfg_minio_max_age_seconds:
        status = 'Stale or unordered MinIO usage'
        raise ValueError(status)
      if source > cached:
        self.cacheapi_save_json({'source_ns': source})
        if self.cacheapi_load_json(default={}).get('source_ns') != source:
          raise ValueError(status)
    except Exception:
      # SDK exceptions can contain the response body. Never log or forward it.
      return self._create_payload(
        status=status, minio_errors_during_analisys=1, minio_poll_time=poll,
        minio_measurement_time=measurement, minio_usage_valid=False,
      )

    self._last_source = source
    quota = self.cfg_max_server_quota
    try:
      if self.cfg_minio_quota_alerts is True and type(quota) in (float, int) and quota > 0:
        self.alerter_add_observation(self.convert_size(total, self.cfg_quota_unit) / quota)
        self._quota_sample = True
      return self._create_payload(
        server_size=total, buckets=buckets, status='MinIO stored usage', minio_errors_during_analisys=0,
        minio_poll_time=poll, minio_measurement_time=measurement, minio_usage_valid=True,
      )
    finally:
      self._quota_sample = False
