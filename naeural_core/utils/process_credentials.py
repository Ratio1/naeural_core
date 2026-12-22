"""Keep inherited credentials out of unrelated subprocesses and command logs."""

import logging
import os
import re
import subprocess
import sys
from codecs import getincrementaldecoder
from hashlib import blake2b


CREDENTIAL_ENV_NAMES = frozenset({
  "EE_CLOUDFLARE_TOKEN_DAUTH_MANAGER",
  "EE_CLOUDFLARE_TOKEN_DEEPLOY_MANAGER",
  "EE_CLOUDFLARE_TOKEN_EPOCH_MANAGER",
  "EE_CLOUDFLARE_TOKEN_LIVENESS_API",
  "EE_CLOUDFLARE_TOKEN_RELEASE_APP",
  "EE_CLOUDFLARE_TOKEN_TUNNELS_MANAGER",
  "EE_GITVER",
  "EE_IPFS_API_KEY_BASE64",
  "EE_MINIO_ACCESS_KEY",
  "EE_MINIO_MONITOR_ACCESS_KEY",
  "EE_MINIO_MONITOR_SECRET_KEY",
  "EE_MINIO_SECRET_KEY",
  "EE_MQTT",
  "EE_NGROK_AUTH_TOKEN",
  # Node-side text generation and model downloads use these configured service credentials.
  "EE_OPENAI",
  "EE_OPENAI_API_KEY",
  "EE_HF_TOKEN",
  "HF_TOKEN",
  # Inference API access and IPinfo geolocation use non-EE node settings.
  "INFERENCE_API_TOKEN",
  "IPINFO_TOKEN",
  "EE_ORACLE_R1FS_SECRET",
  "EE_SWARM_KEY_CONTENT_BASE64",
  # The host credential store reads the key. Its key ID and version are ordinary metadata.
  "REDMESH_SECRET_STORE_KEY",
  "R1EN_SYNC_SECRET",
})
REDACTED = "[REDACTED]"
_KEYWORDS = ("TOKEN", "SECRET", "KEY", "PASS")
# One to three characters often occur incidentally in executable paths, home directories and other settings.
_SHORT_CREDENTIAL_LENGTH = 3
_RETIRED_ANCHOR_LENGTH = _SHORT_CREDENTIAL_LENGTH + 1
_OUTPUT_PREFIX_REDACTION_LENGTH = _SHORT_CREDENTIAL_LENGTH + 1
# At most one diagnostic per essential path and outcome is needed in each node process.
_PATH_NOTICES = set()
# Option suffixes cover application-specific prefixes while leaving options such as --token-file visible.
_SECRET_OPTION = r"(?:--(?:[a-z0-9]+[-_])*(?:authtoken|token|password|pass|secret|(?:api|access|secret)[-_]key)|authtoken|add-authtoken)"
_SECRET_FLAG = re.compile(_SECRET_OPTION, re.IGNORECASE)
# A shell word can combine quoted and unquoted fragments. Also consume incomplete quoted values.
_SHELL_WORD = r"""(?:"(?:\\.|[^"\\])*(?:"|$)|'[^']*(?:'|$)|\\.|[^\s;&|"'\\])+"""
# A standalone secret flag or environment assignment keeps its name and loses its entire value.
_CREDENTIAL_ARGUMENT = re.compile(
  r"(?P<scheme>[a-z][a-z0-9+.-]*://)[^/\s@\"']+@"
  r"|(?<![\w-])(?P<option>" + _SECRET_OPTION +
  r")(?P<separator>=|\s+)(?P<argument>" + _SHELL_WORD + r")"
  r"|(?<![\w-])(?P<name>[a-z_][a-z0-9_]*)=(?P<assigned>" + _SHELL_WORD + r")",
  re.IGNORECASE,
)


def _diagnostic_fold(text):
  """Fold case for diagnostic matching while preserving character positions.

  Parameters
  ----------
  text : str
    Credential or diagnostic text.

  Returns
  -------
  str
    Single-character folds for the case-insensitive literal matcher.

  Examples
  --------
  >>> _diagnostic_fold('Maße İı')
  'maße ii'
  """
  if text.isascii():
    return text.lower()  # Avoid the per-character loop for typical credentials and output.
  folded = []
  for char in text:
    simple = 'i' if char in 'İı' else char.casefold()  # The diagnostic regex also equates these dotted I variants.
    folded.append(simple if len(simple) == 1 else char.lower())  # Skip expansions such as ß to ss.
  return ''.join(folded)


def _fingerprint_index(index, credentials, key):
  """Add literal digests to an independent fingerprint index.

  Parameters
  ----------
  index : tuple
    Short groups, long anchor groups and shortest long length.
  credentials : iterable of str
    Values already normalized for this index.
  key : bytes
    Private process-local fingerprint key.

  Returns
  -------
  tuple
    New index usable by concurrent readers.

  Examples
  --------
  >>> _fingerprint_index(({}, {}, 0), (), b'example')
  ({}, {}, 0)
  """
  previous_short, previous_anchors, shortest = index
  short, anchors = previous_short.copy(), previous_anchors.copy()
  for value in credentials:
    size = len(value)
    fingerprint = blake2b(value.encode('utf-8', 'surrogatepass'), key=key, digest_size=16).digest()
    if size <= _SHORT_CREDENTIAL_LENGTH:
      short[size] = short.get(size, frozenset()) | {fingerprint}
    else:
      # Use a cheap salted anchor before trying the digest of a longer literal.
      anchor = hash((key, value[:_RETIRED_ANCHOR_LENGTH]))
      lengths = anchors.get(anchor, {}).copy()
      lengths[size] = lengths.get(size, frozenset()) | {fingerprint}
      anchors[anchor] = lengths
      shortest = min(shortest or size, size)
  return short, anchors, shortest


class RetiredCredentialFingerprints:
  """Recognize old credential aliases without storing the retired plaintext.

  A per-process key keeps the fingerprints private to this in-memory redactor.
  Length groups skip values too short to contain a credential and let a repeat
  grant reuse its previous fingerprint. Nothing here resolves a credential.

  Parameters
  ----------
  None

  Returns
  -------
  RetiredCredentialFingerprints
    Process-local redaction matcher.

  Examples
  --------
  >>> fingerprints = RetiredCredentialFingerprints()
  >>> fingerprints.remember({'retired-token'})
  >>> fingerprints.matches('prefix-retired-token')
  {'retired-token'}
  """

  def __init__(self):
    self.__key = os.urandom(32)  # Make short retired values harder to infer from a digest alone.
    empty = ({}, {}, 0)
    self.__indexes = (empty, empty, {})  # Publish literal, diagnostic and prefix indexes together.

  def remember(self, credentials):
    """Record fingerprints of credentials that the caller has retired.

    Parameters
    ----------
    credentials : iterable of str
      Nonempty, previously active values. The caller serializes updates.

    Returns
    -------
    None

    Examples
    --------
    >>> RetiredCredentialFingerprints().remember({'retired-token'})
    """
    values = {value for value in credentials if value}
    folded = {_diagnostic_fold(value) for value in values}
    exact, diagnostic, previous_prefixes = self.__indexes
    prefixes = {anchor: groups.copy() for anchor, groups in previous_prefixes.items()}
    for value in folded:
      short = len(value) <= _SHORT_CREDENTIAL_LENGTH
      # Remember partial matches without retaining characters. A complete short value also needs a right boundary.
      for size in range(1, len(value) + int(short)):
        fingerprint = hash((self.__key, value[:size]))
        # A salted final-character anchor avoids testing every prefix length on each drain.
        anchor = hash((self.__key, value[size - 1]))
        groups = prefixes.setdefault(anchor, {})
        key = (size, short)  # Short values must start at a non-alphanumeric boundary.
        groups[key] = groups.get(key, frozenset()) | {fingerprint}
    self.__indexes = (_fingerprint_index(exact, values, self.__key),
                      _fingerprint_index(diagnostic, folded, self.__key), prefixes)

  def matches(self, text, ignore_case=False):
    """Find retired literals already present in the input being filtered.

    Parameters
    ----------
    text : str
      Environment value or command text, read only for the current match.
    ignore_case : bool, optional
      Use diagnostic matching when True, or literal environment matching by default.

    Returns
    -------
    set of str
      Recognized slices of the supplied text.

    Examples
    --------
    >>> RetiredCredentialFingerprints().matches('ordinary')
    set()
    """
    matches = set()
    short, anchors, shortest = self.__indexes[int(ignore_case)]
    normalized = _diagnostic_fold(text) if ignore_case else text
    text_length = len(text)
    for size, fingerprints in short.items():
      for start in range(text_length - size + 1):
        end = start + size
        if (start > 0 and text[start - 1].isalnum()) or (end < text_length and text[end].isalnum()):
          continue  # Match the existing short-secret boundary rule before doing any hashing.
        candidate = normalized[start:end]
        fingerprint = blake2b(candidate.encode('utf-8', 'surrogatepass'), key=self.__key, digest_size=16).digest()
        if fingerprint in fingerprints:
          matches.add(text[start:end])  # Only slices supplied by this redaction caller leave the matcher.
    if anchors:
      for start in range(text_length - shortest + 1):
        anchor = hash((self.__key, normalized[start:start + _RETIRED_ANCHOR_LENGTH]))
        lengths = anchors.get(anchor)
        if lengths is None:
          continue  # Ordinary text gets one lightweight anchor lookup per possible position.
        for size, fingerprints in lengths.items():
          end = start + size
          if end > text_length:
            continue
          candidate = normalized[start:end]
          fingerprint = blake2b(candidate.encode('utf-8', 'surrogatepass'), key=self.__key, digest_size=16).digest()
          if fingerprint in fingerprints:
            matches.add(text[start:end])  # Confirm the complete literal after an anchor match.
    return matches

  def pending_suffix(self, text, folded):
    """Find the longest suffix that might continue into a retired literal.

    Parameters
    ----------
    text : str
      Current stream text, starting with one character of boundary context.
    folded : str
      Case-normalized copy of the same text.

    Returns
    -------
    int
      Number of characters the next drain must see again.

    Examples
    --------
    >>> RetiredCredentialFingerprints().pending_suffix(' word', ' word')
    0
    """
    longest = 0
    anchor = hash((self.__key, folded[-1]))
    for (size, short), fingerprints in self.__indexes[2].get(anchor, {}).items():
      if size <= longest or size >= len(text) or (short and text[-size - 1].isalnum()):
        continue  # Ignore shorter candidates and a short literal inside an ordinary word.
      if hash((self.__key, folded[-size:])) in fingerprints:
        longest = size
    return longest


def _credential_literals(values, texts, ignore_case=False):
  """Collect active values and identify retired values in the current inputs.

  Parameters
  ----------
  values : iterable
    Configured literals and optional process-local retired credential matchers.
  texts : iterable
    Environment or command values subject to matching.
  ignore_case : bool, optional
    Include diagnostic case variants of retired values when True.

  Returns
  -------
  set of str
    Literals needed by this redaction call.

  Examples
  --------
  >>> _credential_literals(('active',), ('example',))
  {'active'}
  """
  values = tuple(values)  # Accept one-shot iterators as well as collections.
  literals = {value for value in values if isinstance(value, str) and value}
  histories = [value for value in values if isinstance(value, RetiredCredentialFingerprints)]
  if histories:
    for text in texts:
      for history in histories:
        literals.update(history.matches(str(text), ignore_case=ignore_case))  # Use only caller-supplied slices.
  return literals


def credential_env_names(environment):
  """Identify credential names in an environment mapping.

  Include established node names and flag additional names for review.
  A keyword match alone gives no information about the associated value.

  Parameters
  ----------
  environment : collections.abc.Iterable of str
    Environment names. A mapping is accepted because iteration yields its keys.

  Returns
  -------
  frozenset
    Names flagged for review, without values.

  Examples
  --------
  >>> credential_env_names({"PATH": "/bin", "EE_MQTT": "example"})
  frozenset({'EE_MQTT'})

  Notes
  -----
  Match names without regard to case and retain their original spelling.
  Values need not be present for a name to be recognized.
  """
  # Match case-insensitively while retaining each original name for environment lookups.
  return frozenset(name for name in environment
                   if name.upper() in CREDENTIAL_ENV_NAMES or any(word in name.upper() for word in _KEYWORDS))


def configured_credential_env_names(environment):
  """Select environment names with confirmed credential semantics.

  Use the explicit list for subprocess filtering and diagnostic redaction.

  Parameters
  ----------
  environment : collections.abc.Iterable of str
    Environment names, or a mapping that yields those names.

  Returns
  -------
  frozenset
    Explicit credential names with their original spelling.

  Examples
  --------
  >>> configured_credential_env_names({"EE_MQTT": "example", "GPG_KEY": "public"})
  frozenset({'EE_MQTT'})

  Notes
  -----
  Keyword-only matches are available through the discovery function.
  """
  # Preserve original spelling for value lookups and compare listed names case-insensitively.
  return frozenset(name for name in environment if name.upper() in CREDENTIAL_ENV_NAMES)


def configured_credential_values(environment):
  """Collect the literals represented by confirmed credential settings.

  The inference API accepts a comma-separated list. Each nonempty trimmed
  entry is independently usable, so keep those entries private as well.

  Parameters
  ----------
  environment : collections.abc.Mapping
    Node or application environment to inspect.

  Returns
  -------
  set of str
    Nonempty credential values.

  Examples
  --------
  >>> "first" in configured_credential_values({"INFERENCE_API_TOKEN": "first, second"})
  True
  """
  values = set()
  for name in configured_credential_env_names(environment):
    value = environment[name]  # Match values under their original spelling.
    if not isinstance(value, str) or not value:
      continue  # Empty and non-text settings cannot supply command literals.
    values.add(value)  # Keep the whole configured value available for masking.
    if name.upper() == "INFERENCE_API_TOKEN":
      values.update(token for part in value.split(",") if (token := part.strip()))  # Match the API's parser.
  return values


def _environment_contains_credential(value, secret):
  """Recognize a known credential in an environment value.

  Short credentials match between non-alphanumeric boundaries. Longer
  credentials match as case-sensitive literal substrings.

  Parameters
  ----------
  value, secret : str
    Environment value and a nonempty known credential to compare.

  Returns
  -------
  bool
    Whether the setting contains a recognizable copy of the credential.

  Examples
  --------
  >>> _environment_contains_credential("route/x/end", "x")
  True
  >>> _environment_contains_credential("example", "x")
  False
  """
  # A literal search handles ordinary-length credentials and quickly excludes most short candidates.
  if secret not in value:
    return False
  if len(secret) > _SHORT_CREDENTIAL_LENGTH:
    return True
  # [^\W_] denotes a Unicode letter or digit. Punctuation such as an underscore separates components.
  return re.search(r"(?<![^\W_])" + re.escape(secret) + r"(?![^\W_])", value) is not None


def remove_credential_aliases(environment, credentials):
  """Remove copies of a known node credential from an app's environment.

  Keep the app's own variables, including credentials scoped to that app.

  Parameters
  ----------
  environment : dict
    Environment selected for the app.
  credentials : iterable
    Nonempty active credential literals and retired credential matchers.

  Returns
  -------
  dict
    Environment with values that contain a known node credential removed.

  Examples
  --------
  >>> remove_credential_aliases({'ALIAS': 'prefix-example', 'MODE': 'local'}, ('example',))
  {'MODE': 'local'}
  """
  return _filter_environment(environment, (), credentials)  # Preserve separately scoped app credentials by name.


def _system_child_path(name):
  """Obtain an essential path independently of the environment being filtered.

  On POSIX, use the running interpreter and the platform search path for
  PATH, or the effective user's account record for HOME.

  Parameters
  ----------
  name : str
    The essential setting, PATH or HOME.

  Returns
  -------
  str or None
    Absolute, searchable directories, or None when no such source is available.

  Examples
  --------
  >>> isinstance(_system_child_path("PATH"), (str, type(None)))
  True
  """
  # Windows account lookup and default PATH have different sources and trust rules.
  if os.name != "posix":
    return None
  if name == "HOME":
    try:
      # Use the effective account, independently of HOME and shell expansion.
      import pwd
      directories = (pwd.getpwuid(os.geteuid()).pw_dir,)
    except (ImportError, KeyError, OSError):
      # Containers can run under a numeric user without an account entry.
      return None
  else:
    # Keep the active Python environment usable even when its interpreter is outside the platform search path.
    interpreter_dir = os.path.dirname(sys.executable or "")
    directories = os.defpath.split(os.pathsep)
    # A literal path separator in the interpreter directory would introduce spurious search entries.
    if os.pathsep not in interpreter_dir:
      directories.insert(0, interpreter_dir)
  # Relative or inaccessible entries cannot provide a reliable working directory for this process.
  usable = (path for path in directories if isinstance(path, str) and os.path.isabs(path) and os.path.isdir(path)
            and os.access(path, os.X_OK, effective_ids=os.access in os.supports_effective_ids))
  return os.pathsep.join(dict.fromkeys(usable)) or None


def child_environment(environment, extra_values=()):
  """Copy only environment settings safe for an unrelated child process.

  Remove named credentials, aliases and values embedding a credential.
  A configured inference token list contributes its individual entries.
  For one to three characters, recognize a complete component so ordinary
  words containing the same characters can still reach the child.

  Parameters
  ----------
  environment : collections.abc.Mapping of str to str
    Parent environment.
  extra_values : iterable, optional
    Scoped live credential literals and retired credential matchers.

  Returns
  -------
  dict
    Ordinary inherited settings.

  Examples
  --------
  >>> child_environment({"PATH": "/bin", "EE_MQTT": "example"})
  {'PATH': '/bin'}

  Notes
  -----
  Named credential variables are removed even if empty. Empty credential
  values do not match unrelated variables. Matching is case-sensitive.
  A short credential bounded by punctuation or whitespace is withheld,
  even in an ordinary setting. Inside an alphanumeric word the same text
  could be an incidental match or a concatenated copy. When a supplied PATH
  or HOME contains a short credential component, rebuild that setting from
  independent system sources. Omit it if a safe default is unavailable.
  """
  # Identify all named credentials once so ordinary keys need only a literal value check.
  names = configured_credential_env_names(environment)
  # Include configured literals such as individual inference tokens and scoped tunnel credentials.
  return _filter_environment(environment, names, (*configured_credential_values(environment), *extra_values))


def _filter_environment(environment, names, credentials):
  """Select child environment values and restore independently safe essential paths.

  Parameters
  ----------
  environment : dict
    Candidate environment mapping.
  names : iterable of str
    Credential variable names to omit, independently of their current values.
  credentials : iterable
    Active credential literals and retired credential matchers.

  Returns
  -------
  dict
    Filtered environment that preserves independently safe PATH and HOME values.

  Examples
  --------
  >>> _filter_environment({'MODE': 'local', 'ALIAS': 'hidden-token'}, (), ('hidden-token',))
  {'MODE': 'local'}
  """
  credentials = tuple(credentials)  # Reuse the same redaction inputs for essential-path checks.
  values = _credential_literals(credentials, environment.values())
  # Both inherited and scoped credentials receive the same copy and component checks.
  child = {name: value for name, value in environment.items()
           if name not in names and not any(_environment_contains_credential(str(value), secret) for secret in values)}
  # Only recover a present essential setting that was actually filtered.
  for name in ("PATH", "HOME"):
    if name not in environment or name in child:
      continue
    # A short component can collide with public directory names. Discard the whole supplied value.
    if any(len(secret) <= _SHORT_CREDENTIAL_LENGTH and _environment_contains_credential(environment[name], secret)
           for secret in values):
      replacement = _system_child_path(name)
      # An independent default can contain a public short component, but never export an exact or longer credential.
      if replacement:
        replacement_secrets = _credential_literals(credentials, (replacement,))
        if replacement not in replacement_secrets and not any(
          secret in replacement for secret in replacement_secrets if len(secret) > _SHORT_CREDENTIAL_LENGTH
        ):
          child[name] = replacement
    # Report only the affected setting and outcome, once each, including unsupported platform/account lookups.
    outcome = "rebuilt from system settings" if name in child else "omitted"
    if (name, outcome) not in _PATH_NOTICES:
      _PATH_NOTICES.add((name, outcome))
      logging.getLogger(__name__).warning("Child environment %s %s after credential filtering.", name, outcome)
  return child


def redact_environment_value(value, credentials, name=None):
  """Render one environment value for a diagnostic snapshot.

  Preserve ordinary words that overlap a short credential. Apply the
  command redactor to recognizable credentials and structured secret fields.

  Parameters
  ----------
  value : str
    String about to be written in a diagnostic environment snapshot.
  credentials : iterable
    Known parent and application credential literals and retired credential matchers.
  name : str, optional
    Setting name used to verify a public system path before writing it.

  Returns
  -------
  str
    Display value with sensitive material redacted.

  Examples
  --------
  >>> redact_environment_value("ordinary", ["o"])
  'ordinary'
  """
  # Keep the existing diagnostic treatment of longer literals, including case variants.
  literals = {secret for secret in _credential_literals(credentials, (value,), ignore_case=True) if (
    len(secret) > _SHORT_CREDENTIAL_LENGTH or _literal_matcher((secret,)).search(value)
  )}
  # A snapshot can supply dotenv to the app. Preserve a verified system path containing a public short component.
  if (name in ("PATH", "HOME") and any(len(secret) <= _SHORT_CREDENTIAL_LENGTH for secret in literals)
      and value == _system_child_path(name)):
    # Continue redacting a full-value alias or a longer credential anywhere in the system setting.
    literals = {secret for secret in literals if secret == value or len(secret) > _SHORT_CREDENTIAL_LENGTH}
  # The diagnostic still masks credential assignments, command options and URL user information.
  return redact_command(value, {}, extra_values=literals)


def _literal_matcher(literals):
  """Compile credential literals using the diagnostic boundary rule.

  Parameters
  ----------
  literals : iterable of str
    Nonempty credential strings.

  Returns
  -------
  re.Pattern or None
    Pattern matching longer values first and requiring boundaries on short values.

  Examples
  --------
  >>> bool(_literal_matcher({'canary'}).search('prefix-canary'))
  True
  """
  patterns = [re.escape(secret) if len(secret) > _SHORT_CREDENTIAL_LENGTH
              else r"(?<![^\W_])" + re.escape(secret) + r"(?![^\W_])"
              for secret in sorted(literals, key=len, reverse=True)]
  return re.compile("|".join(patterns), re.IGNORECASE) if patterns else None


def redact_credential_output(value, credentials):
  """Mask known credentials in text read from a component's output stream.

  Parameters
  ----------
  value : str
    Output from one read of the stream.
  credentials : iterable
    Known live credentials and retired credential matchers.

  Returns
  -------
  str
    Original text with recognizable credential values masked.

  Examples
  --------
  >>> redact_credential_output('lookup: private-value', ('private-value',))
  'lookup: [REDACTED]'
  """
  matcher = _literal_matcher(_credential_literals(credentials, (value,), ignore_case=True))
  return matcher.sub(REDACTED, value) if matcher is not None else value


class _CredentialOutputStream:
  """Keep the undecided suffix and UTF-8 decoder for a single child pipe.

  Parameters
  ----------
  None

  Returns
  -------
  _CredentialOutputStream
    State for one stdout or stderr reader.

  Examples
  --------
  >>> stream = _CredentialOutputStream()
  >>> stream.redact(b'working\n', ())
  'working\n'
  """

  def __init__(self):
    self.__decode = getincrementaldecoder('utf-8')(errors='replace')  # A UTF-8 character may straddle drain calls.
    self.__tail = ''  # Only an undecided suffix can remain after a drain.
    self.__masked = 0  # Leading characters of that suffix already covered by an emitted marker.
    self.__left = ' '  # One synthetic alphanumeric or non-alphanumeric boundary for short literals.

  def redact(self, chunk, credentials, final=False):
    """Return text safe to forward now, with a final drain at EOF or shutdown.

    Parameters
    ----------
    chunk : bytes or str
      Newly drained output, with original bytes when a pipe supports them.
    credentials : iterable
      Current literal values and retired fingerprint matchers.
    final : bool, optional
      Resolve any remaining ambiguity at the end of the stream.

    Returns
    -------
    str
      Ready-to-forward output with recognizable credentials masked.

    Examples
    --------
    >>> stream = _CredentialOutputStream()
    >>> stream.redact(b'status: priva', ('private',))
    'status: '
    >>> stream.redact(b'te\n', ('private',), final=True)
    '[REDACTED]\n'
    """
    decoded = chunk if isinstance(chunk, str) else self.__decode.decode(chunk, final=final)
    if not decoded and not final:
      return ''  # A silent poll cannot establish a right boundary or complete a pending prefix.
    text = self.__left + self.__tail + decoded
    credentials = tuple(credentials)  # Scope live values to this drain; the stream retains no old credentials.
    pending = 0
    folded = _diagnostic_fold(text)
    for secret in credentials:
      if isinstance(secret, RetiredCredentialFingerprints):
        pending = max(pending, secret.pending_suffix(text, folded))
      elif isinstance(secret, str) and secret:
        short = len(secret) <= _SHORT_CREDENTIAL_LENGTH
        end = min(len(text) - 1, len(secret) if short else len(secret) - 1)
        literal = _diagnostic_fold(secret)
        if folded[-1] in literal[:end]:
          for size in range(end, pending, -1):
            if folded.endswith(literal[:size]) and (not short or not text[-size - 1].isalnum()):
              pending = size  # Withhold only suffixes that can still begin a credential.
              break
    if final and pending < _OUTPUT_PREFIX_REDACTION_LENGTH:
      pending = 0  # Keep ordinary truncated output when it only shares a few ambiguous characters.
    cut = len(text) - pending
    matcher = _literal_matcher(_credential_literals(credentials, (text,), ignore_case=True))
    parts, covered = [], 1 + self.__masked  # The first character supplies lookbehind and never reaches the output.
    if matcher is not None:
      match = matcher.search(text, 1)
      while match is not None and match.start() < max(cut, covered):
        if match.start() >= covered:
          parts.extend((text[covered:match.start()], REDACTED))  # Overlapping matches share a redaction marker.
        covered = max(covered, match.end())
        match = matcher.search(text, match.start() + 1)  # A later credential may start inside an earlier match.
    parts.append(text[covered:cut])
    if final and covered <= cut < len(text):
      parts.append(REDACTED)  # EOF cannot finish a distinctive credential prefix; release no raw prefix.
    self.__left = '0' if not final and text[cut - 1].isalnum() else ' '
    self.__tail = '' if final else text[cut:]  # At most the longest possible dangling literal prefix remains.
    self.__masked = 0 if final else max(0, covered - cut)  # The next match can extend a previously masked region.
    return ''.join(parts)


# The Edge Docker log stream uses the same incremental masking as Core subprocess pipes.
CredentialOutputStream = _CredentialOutputStream


def read_credential_output(reader, credentials, final=False):
  """Drain and redact a child's stdout or stderr before forwarding it.

  Parameters
  ----------
  reader : LogReader
    Reader dedicated to a single pipe and child lifetime.
  credentials : iterable
    Current literals and retired fingerprint matchers.
  final : bool, optional
    Flush retained output once the caller finishes with this reader.

  Returns
  -------
  str
    Safe output available for this drain.

  Examples
  --------
  >>> read_credential_output(reader, ())  # doctest: +SKIP
  'ready\n'
  """
  final = final or getattr(reader, 'exited', False) is True  # If EOF was observed, the producer has finished appending.
  stream = reader.__dict__.get('_credential_output_stream')
  if stream is None:
    if not credentials:
      return reader.get_next_characters()  # Standalone plugins retain their original reader behavior.
    stream = reader._credential_output_stream = _CredentialOutputStream()
  chunk = reader.get_next_characters(decode=None)  # Keep separate byte-to-text state on each private pipe.
  return stream.redact(chunk, credentials, final=final)


def redact_command(command, environment, extra_values=()):
  """Render a command or diagnostic without its credential values.

  Keep command text as text and command vectors as lists.

  Parameters
  ----------
  command : str or sequence of str
    Text to redact or the command's individual arguments.
  environment : collections.abc.Mapping
    Credential values that may appear outside a named command option.
  extra_values : iterable, optional
    Scoped live literals and retired credential matchers that need the same redaction.

  Returns
  -------
  str or list
    Command retaining its executable, options and non-secret values.

  Examples
  --------
  >>> redact_command("tool --token 'two words' --mode normal", {})
  'tool --token [REDACTED] --mode normal'

  Notes
  -----
  Known literals are considered longest first. Credential options and
  assignment names are retained. An ordinary assignment loses its whole
  value if it contains a complete known credential.
  """
  # Match longer complete values first to avoid disclosing the remainder of overlapping credentials.
  texts = (command,) if isinstance(command, str) else tuple(command)
  secrets = _credential_literals(extra_values, texts, ignore_case=True)
  # Include credentials declared by name in the calling process or app environment.
  secrets.update(configured_credential_values(environment))
  # A short credential must be a complete component so ordinary command words remain visible.
  # Use the same literal matching for assignments and for independent command arguments.
  literal_matcher = _literal_matcher(secrets)
  # Replace literals and structured arguments in one pass so placeholders are not processed again.
  matcher = re.compile(_CREDENTIAL_ARGUMENT.pattern + (r"|(?P<literal>" + literal_matcher.pattern + ")"
                                                       if literal_matcher else ""), re.IGNORECASE)

  def replace(match):
    """Retain the matched option or assignment name while masking its value.

    Handle URL user information, credential options, assignments and known
    literals through the same regular expression pass.

    Parameters
    ----------
    match : re.Match
      A named option, an assignment, or a known credential value.

    Returns
    -------
    str
      The text safe for logging.

    Examples
    --------
    >>> replace(matcher.search("--token hidden"))
    '--token [REDACTED]'

    Notes
    -----
    Only the matched text is replaced. Other shell words stay available for
    diagnostics.
    """
    if match["scheme"]:
      # URL user information can contain credentials even without a named option.
      return match["scheme"] + REDACTED + "@"
    if match["option"]:
      # Preserve the option and original separator.
      return match["option"] + match["separator"] + REDACTED
    if match["name"]:
      # Preserve ordinary assignments, while masking an exact credential appearing in their value.
      return match["name"] + "=" + (
        REDACTED if match["name"].upper() in CREDENTIAL_ENV_NAMES
        or (literal_matcher and literal_matcher.search(match["assigned"])) else match["assigned"]
      )
    return REDACTED

  if isinstance(command, str):
    return matcher.sub(replace, command)
  # An argv element can itself contain whitespace. Mask the whole next element of a credential flag.
  output, redact_next = [], False
  for arg in texts:
    # Keep inline option values separate so an argument containing spaces is never partially exposed.
    flag, separator, _ = arg.partition("=")
    if redact_next:
      # Mask the entire argument, including any spaces or punctuation.
      output.append(REDACTED)
    elif separator and _SECRET_FLAG.fullmatch(flag):
      # Preserve the flag when its credential was passed with an equals sign.
      output.append(flag + "=" + REDACTED)
    elif separator and flag.upper() in CREDENTIAL_ENV_NAMES:
      # A vector assignment's whole value belongs to its environment key.
      output.append(flag + "=" + REDACTED)
    else:
      # Apply ordinary assignments and known literal checks to each non-option argument.
      output.append(matcher.sub(replace, arg))
    # Consume the next value only for a standalone option that was itself kept.
    redact_next = not redact_next and _SECRET_FLAG.fullmatch(arg) is not None
  return output


def launch_with_tunnel_token(token, **popen_kwargs):
  """Start cloudflared with its configured credential on standard input.

  The command uses ``--token-file /dev/stdin``. The parent stages the token
  in a private anonymous pipe and closes both descriptors before returning.

  Parameters
  ----------
  token : str or None
    Token to read through standard input, or None for an ordinary launch.
  **popen_kwargs
    Subprocess options, including the token-free command in ``args``.
    Omit ``stdin`` when a token supplies that stream.

  Returns
  -------
  subprocess.Popen
    The launched command.

  Raises
  ------
  OSError
    Creating, writing or closing the pipe failed, or the subprocess could
    not be started. A nonblocking pipe write may raise ``BlockingIOError``.
  ValueError
    A write staged fewer bytes than the UTF-8 token contains, or a subprocess
    option was rejected. A token that cannot be encoded raises
    ``UnicodeEncodeError``.

  Examples
  --------
  >>> launch_with_tunnel_token(None, args=["cloudflared", "--version"])  # doctest: +SKIP

  Notes
  -----
  Launch only after the whole token is staged. Closing the write end gives
  cloudflared EOF. Pipe capacity is platform-dependent and measured in
  encoded bytes.
  """
  if token is None:
    return subprocess.Popen(**popen_kwargs)
  # The read descriptor is used only as the subprocess's stdin.
  read_fd, write_fd = os.pipe()
  try:
    try:
      # Stage the full token before launch without waiting on a child or a full pipe.
      os.set_blocking(write_fd, False)
      # A pipe consumes UTF-8 bytes, so compare the write against the encoded size.
      data = token.encode("utf-8")
      if os.write(write_fd, data) != len(data):
        # Abort before Popen so a partial write never launches with a truncated token.
        raise ValueError("Cloudflare token exceeds the standard-input pipe capacity.")
    finally:
      # EOF lets cloudflared finish reading the token file.
      os.close(write_fd)
    # Popen duplicates this descriptor onto stdin in the child.
    return subprocess.Popen(stdin=read_fd, **popen_kwargs)
  finally:
    # The parent cannot reuse the one-use input stream after this launch.
    os.close(read_fd)
