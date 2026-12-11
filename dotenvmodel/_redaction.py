"""Credential-redaction helpers shared across display paths.

Kept dependency-free (stdlib only) so both ``exceptions`` and ``types`` can
import it without creating an import cycle.

Masking philosophy — deliberately asymmetric. These helpers run only on
error/describe/``repr`` display paths, where over-masking a benign value
(``sort_key=name`` shown as ``sort_key=***``) costs a little debug context,
while under-masking leaks a credential. So the classifier keeps NO benign
carve-out lists: any key with a secret-word token is masked, and the word
list is the single place to maintain.

Known, documented non-goals (use ``SecretStr`` for these):
- secrets embedded in a URL *path* segment (Slack webhooks, ``/bot<token>/``);
- plain non-URL secret values and secrets inside containers/JSON bodies;
- ``user:pw@host`` shapes buried mid-string (only a leading one is masked).
"""

import re
from collections.abc import Iterator
from urllib.parse import ParseResult, unquote, unquote_plus, urlparse, uses_netloc

__all__ = ["iter_url_component_secrets", "redact_url_password"]

_MASK = "***"

# A key is sensitive when ANY of its separator/camelCase tokens is one of
# these words, or the separator-stripped whole key matches (``session_id`` ->
# ``sessionid``, ``connection_string`` -> ``connectionstring``). Exact token
# equality keeps lookalikes benign: ``keyword``/``monkey``/``authors``/
# ``oauth``/``bypass``/``passwordless`` never match.
_SECRET_WORDS = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "pass",
        "passphrase",
        "passcode",
        "secret",
        "credential",
        "credentials",
        "apikey",
        "key",
        "token",
        "auth",
        "authorization",
        "assertion",
        "signature",
        "sig",
        "hmac",
        "jwt",
        "bearer",
        "sessionid",
        "jsessionid",
        "phpsessid",
        "sid",
        "session",
        "otp",
        "totp",
        "sas",
        "saml",
        "verifier",
        "challenge",
        "pin",
        "cvv",
        "cvc",
        "pat",
        "license",
        "dsn",
        "connectionstring",
        "connstr",
    }
)

# Credential only as the ENTIRE key: OAuth's bare ``?code=`` masks, while
# ``status_code``/``error_code`` (debug-critical) stay visible.
_SECRET_WHOLE_ONLY = frozenset({"code"})

# Glued (separator-less) suffixes, e.g. ``sslpassword`` / ``xapikey``.
_SECRET_SUFFIXES = (
    "password",
    "passphrase",
    "passcode",
    "signature",
    "apikey",
    "connectionstring",
    "connstr",
)

# Prefixes that make a glued (separator-less) ``*key``/``*token``/``*secret``
# compound a credential: ``secretkey``, ``accesstoken``, ``clientsecret``.
_CREDENTIAL_PREFIXES = frozenset(
    {
        "secret",
        "access",
        "private",
        "api",
        "client",
        "signing",
        "encryption",
        "refresh",
        "session",
        "shared",
        "master",
        "auth",
        "bearer",
        "consumer",
        "sas",
        "ssl",
        "account",
        "storage",
    }
)

# Split camelCase and ACRONYMBoundaries (HMACKey -> HMAC, Key).
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_SEPARATORS = re.compile(r"[-_.]+")
# Regex fallback for non-anchored/embedded URLs: mask the userinfo password
# (scheme://user:PW@). The password class allows '@'/':' and backtracks to the
# last '@' before the path, so an unescaped '@' in the password is fully masked.
# It cannot cross whitespace, so anchored URLs use _redact_authority instead.
_USERINFO_PW = re.compile(r"(://[^:/?#@\s]*:)[^/?#\s]+(@)")
# Anchored ``scheme://`` prefix after the leading C0/space characters that
# urlsplit ignores. Prose with an embedded URL keeps ``_USERINFO_PW``.
_ANCHORED_SCHEME = re.compile(r"^[\x00-\x20]*[A-Za-z][A-Za-z0-9+.-]*://")
# Anchored single-slash typo (``postgresql:/user:pw@host/db``), never ``://``
# or ``:///``. urlparse puts everything after ``:/`` in ``path`` with an empty
# ``netloc``, so authority redaction would otherwise miss the userinfo.
_ONE_SLASH_SCHEME = re.compile(r"^[\x00-\x20]*[A-Za-z][A-Za-z0-9+.-]*:/(?!/)")
_NETWORK_PATH = re.compile(r"^[\x00-\x20]*//")
# Where urllib.parse ends the authority after stripping ASCII tabs/newlines
# (``;`` is not a separator, it is data).
_AUTHORITY_TERMINATORS = frozenset("/?#")
# Scheme-less userinfo (the forgot-the-scheme typo: ``dbuser:pw@host/db``).
# urlparse reads ``dbuser`` as the scheme there, so the netloc path never
# fires; anchored at the start so prose with colons is left alone.
_SCHEMELESS_PW = re.compile(r"^([^:/?#@\s]+:)[^/?#\s]+(@)(?=[^/?#\s@]*[/:])")


def _is_sensitive_key(key: str) -> bool:
    """True if a query/fragment/params key names a credential.

    Any secret-word token masks (``access_token``, ``db_pass``,
    ``api_key_v2beta`` — the qualifier tokens don't hide the match), plus a
    stripped-whole-key check for separator-spanning words and a suffix/prefix
    check for glued forms like ``sslpassword``/``secretkey``. No benign
    carve-outs: ``sort_key``/``page_token`` mask too, by design (see module
    docstring).
    """
    raw = unquote_plus(key).strip()
    if not raw:
        return False

    k = _CAMEL.sub("_", raw).lower()
    tokens = [t for t in _SEPARATORS.split(k) if t]
    if not tokens:
        return False
    stripped = "".join(tokens)

    if stripped in _SECRET_WHOLE_ONLY:
        return True
    # A secret-word token (or its plural: passwords/tokens/keys).
    if any(t in _SECRET_WORDS or (t.endswith("s") and t[:-1] in _SECRET_WORDS) for t in tokens):
        return True
    # A secret word spanning separators (session_id -> sessionid).
    if stripped in _SECRET_WORDS:
        return True
    if _is_glued_credential(stripped):
        return True
    return any(stripped.endswith(sfx) for sfx in _SECRET_SUFFIXES)


def _is_glued_credential(stripped: str) -> bool:
    """True for separator-less compounds like ``secretkey`` / ``accesstoken``."""
    for suffix in ("key", "token", "secret", "password"):
        if stripped.endswith(suffix) and len(stripped) > len(suffix):
            prefix = stripped[: -len(suffix)]
            # ``secretaccesskey`` -> prefix ``secretaccess`` starts with ``secret``.
            if any(prefix.startswith(p) for p in _CREDENTIAL_PREFIXES):
                return True
    return False


def _redact_pairs(component: str) -> tuple[str, bool]:
    """Mask sensitive values in an ``&``-separated key=value string.

    Per the WHATWG URL standard, ``&`` is the only separator; a ``;`` is data
    and stays inside its value. A sensitive key masks its whole value
    (including any ``;`` tail). Defensively, a legacy ``;``-glued sub-pair
    inside a *benign* key's value (``db=0;password=x``) is also masked, pair
    by pair. Non-sensitive pairs are preserved byte-for-byte. Returns the
    (possibly rewritten) component and whether anything changed.
    """
    changed = False
    parts = component.split("&")
    for i, part in enumerate(parts):
        key, sep, value = part.partition("=")
        if sep and value and _is_sensitive_key(key):
            parts[i] = f"{key}={_MASK}"
            changed = True
            continue
        if ";" in part:
            subs = part.split(";")
            sub_changed = False
            for j, sub in enumerate(subs):
                skey, ssep, svalue = sub.partition("=")
                if ssep and svalue and _is_sensitive_key(skey):
                    subs[j] = f"{skey}={_MASK}"
                    sub_changed = True
            if sub_changed:
                parts[i] = ";".join(subs)
                changed = True
    return ("&".join(parts), changed) if changed else (component, False)


def _iter_sensitive_pair_values(component: str, *, primary_sep: str = "&") -> Iterator[str]:
    """Yield raw sensitive values from a key=value URL component.

    Uses ``primary_sep`` (``";"`` for URL ``;``-params, ``"&"`` for query and
    fragment components) and falls back to splitting legacy ``;`` sub-pairs
    inside non-sensitive ``&`` entries, reusing :func:`_is_sensitive_key`.
    """
    for part in component.split(primary_sep):
        key, sep, value = part.partition("=")
        if sep and value and _is_sensitive_key(key):
            yield value
            continue
        if primary_sep != ";" and ";" in part:
            for sub in part.split(";"):
                skey, ssep, svalue = sub.partition("=")
                if ssep and svalue and _is_sensitive_key(skey):
                    yield svalue


def iter_url_component_secrets(parsed: ParseResult) -> Iterator[str]:
    """Yield sensitive credential values from ``;``-params, query, and fragment.

    Reuses the exact sensitive-key classifier behind :func:`redact_url_password`.
    Each matched value is yielded raw and, when percent-encoded, URL-decoded
    via :func:`urllib.parse.unquote` (matching ``BaseDsn.password``) so
    scrubbers match both wire and decoded forms.
    """
    for component, primary_sep in (
        (parsed.params, ";"),
        (parsed.query, "&"),
        (parsed.fragment, "&"),
    ):
        if not component:
            continue
        for raw in _iter_sensitive_pair_values(component, primary_sep=primary_sep):
            yield raw
            decoded = unquote(raw)
            if decoded != raw:
                yield decoded


def _is_valid_port(text: str) -> bool:
    """True for ASCII digits numerically in 0..65535, ignoring leading zeros."""
    if not (text.isascii() and text.isdigit()):
        return False
    # Leading zeros are legal in a port, and ``int`` rejects very long digit
    # strings, so trim zeros before the range check.
    significant = text.lstrip("0")
    return len(significant) <= 5 and (not significant or int(significant) <= 65535)


def _split_host_port(entry: str) -> tuple[str, str] | None:
    """Split one authority entry into ``(host, port)``; None when portless.

    Bracketed IPv6 literals keep their colons inside the brackets, so only a
    colon after ``]`` can introduce a port. An unterminated bracket (the
    ``http://[::1`` typo) has no unambiguous port position and is left for the
    caller.
    """
    closing = entry.find("]") if entry.startswith("[") else -1
    if entry.startswith("[") and closing < 0:
        return None
    separator = entry.find(":", closing + 1)
    if separator < 0:
        return None
    # Check the whole tail, not just the stdlib port after its last colon: a
    # password such as ``pa:123`` must not survive merely because it ends in
    # digits. Masking starts at the first external colon for the same reason.
    return entry[:separator], entry[separator + 1 :]


def _redact_hostlist(hostlist: str) -> str:
    """Mask a port-position credential in a comma-separated host list.

    ``urllib.parse`` reads everything after the last ``:`` of an entry as its
    port, so a password mistakenly pasted there (``dbuser:secret``) is a
    non-empty, non-numeric port. Mask that entry and its whole comma tail.
    """
    entries = hostlist.split(",")
    for index, entry in enumerate(entries):
        split = _split_host_port(entry)
        if split is None:
            continue
        host, port = split
        if port and not _is_valid_port(port):
            return ",".join((*entries[:index], f"{host}:{_MASK}"))
    return hostlist


def _redact_userinfo(authority: str) -> str:
    """Mask any userinfo password in ``authority``, leaving the host list intact.

    ``urllib.parse`` splits userinfo at the last ``@``, so splitting the same
    way keeps a password containing ``@`` (or ``:``, ``;``, spaces) whole.
    """
    userinfo, at, hostlist = authority.rpartition("@")
    if at:
        username, colon, password = userinfo.partition(":")
        if colon and password:
            return f"{username}:{_MASK}@{hostlist}"
    return authority


def _redact_authority(authority: str) -> str:
    """Mask any credential carried by a URL authority.

    Masks userinfo via ``_redact_userinfo`` and then checks the host list too:
    even with userinfo present, a stray password can occupy a port slot
    (``user@host:secret``), and with no userinfo at all (``dbuser:secret``)
    that is the only place it can be. A non-empty port that is not a valid
    0..65535 integer masks its entry and comma tail, so single- and multi-host
    password typos both fail closed.
    """
    userinfo, at, hostlist = _redact_userinfo(authority).rpartition("@")
    return f"{userinfo}{at}{_redact_hostlist(hostlist)}"


def _authority_end(value: str, start: int) -> int:
    """Index where the authority beginning at ``start`` ends."""
    for index in range(start, len(value)):
        if value[index] in _AUTHORITY_TERMINATORS:
            return index
    return len(value)


def _redact_one_slash_userinfo(value: str) -> str:
    """Mask userinfo in a one-slash scheme typo (``postgresql:/user:pw@host/db``).

    Only the first segment after ``:/`` is inspected and only for userinfo
    (``@`` present), never port-position colons, so benign paths like
    ``file:/dir:v1/foo`` and deeper path segments like ``postgresql:/path/u:p@h``
    stay untouched.
    """
    match = _ONE_SLASH_SCHEME.match(value)
    if not match:
        return value
    start = match.end()
    end = _authority_end(value, start)
    segment = value[start:end]
    if "@" not in segment:
        return value
    redacted = _redact_userinfo(segment)
    if redacted == segment:
        return value
    return value[:start] + redacted + value[end:]


def _redact_params_query_fragment(value: str) -> str:
    """Redact sensitive ``;``-params, query, and fragment values in ``value``."""
    head, fragment_sep, fragment = value.partition("#")
    head, query_sep, query = head.partition("?")
    head, params_sep, params = head.partition(";")
    if params_sep:
        params = _redact_pairs(params)[0]
    if query_sep:
        query = _redact_pairs(query)[0]
    if fragment_sep:
        fragment = _redact_pairs(fragment)[0]
    return head + params_sep + params + query_sep + query + fragment_sep + fragment


def _redact_malformed_url(value: str) -> str:
    """Redact a URL ``urlparse`` rejects (bad IPv6, NFKC netloc, ...).

    ``urlparse`` cannot split these, so an anchored ``scheme://`` authority is
    sliced by hand and masked with ``_redact_authority`` (which tolerates the
    spaces and ``@``/``:``/``;`` characters that made parsing fail). A
    non-anchored string or an embedded URL in the tail keeps the
    ``_USERINFO_PW`` regex. Pair redaction runs after authority masking, so a
    semicolon in a password is already hidden while params without a path are
    still redacted.
    """
    match = _ANCHORED_SCHEME.match(value)
    if not match:
        return _redact_params_query_fragment(_USERINFO_PW.sub(rf"\1{_MASK}\2", value))

    start = match.end()
    end = _authority_end(value, start)
    authority = _redact_authority(value[start:end])
    tail = _USERINFO_PW.sub(rf"\1{_MASK}\2", value[end:])
    return _redact_params_query_fragment(value[:start] + authority + tail)


def redact_url_password(value: str) -> str:
    """Return ``value`` with any URL credential replaced by ``***``.

    Masks the userinfo password (``user:pass@host`` -> ``user:***@host``,
    including the scheme-less typo form ``user:pass@host`` with no ``//``,
    the one-slash typo form ``scheme:/user:pass@host``, and unparseable
    multi-host URLs whose password contains spaces), a credential sitting in
    an authority's invalid port position (``dbuser:secret`` -> ``dbuser:***``),
    and the value of any sensitive key in the query string, fragment, or
    ``;``-params component (``?password=`` / ``#access_token=`` /
    ``http://h/path;password=`` — ``urlparse`` exposes ``params`` only for
    ``uses_params`` schemes and scheme-less URLs, so a ``;`` inside another
    scheme's path, ``postgresql://h/db;password=x``, is unmasked path data).
    Host, port, and non-sensitive parameters are preserved verbatim, and the
    URI's ``//`` survives redaction even on an empty-netloc authority whose
    scheme is outside ``uses_netloc`` (``postgresql:///db?password=x`` ->
    ``postgresql:///db?password=***``). A string without any credential-shaped
    part is returned unchanged, so this is safe to call on arbitrary values.
    """
    # Scheme-less userinfo: urlparse would read the username as the scheme, so
    # mask a leading `user:pw@host/…` up front (anchored + a path/port lookahead
    # so `https://…` and email-shaped `cc:john@example.com` are left alone). Done
    # unconditionally so a later `://` (e.g. in a redirect param) can't skip it.
    # Follow with the one-slash scheme typo (`scheme:/user:pw@host/…`), where
    # urlparse would move userinfo into `path` with an empty `netloc`.
    prefix_masked = _redact_one_slash_userinfo(_SCHEMELESS_PW.sub(rf"\1{_MASK}\2", value))

    try:
        parsed = urlparse(prefix_masked)
    except ValueError:
        # Malformed URL (e.g. bad IPv6). urlparse cannot split it, but no
        # userinfo, port-position, or query/fragment secret may leak.
        return _redact_malformed_url(prefix_masked)

    # urlsplit removes ASCII tabs/newlines before exposing netloc. Redact the
    # corresponding raw authority instead: otherwise a port-position credential
    # such as ``12\n34`` looks like valid port 1234 and the original secret is
    # returned untouched. A scheme-less network-path reference has the same
    # raw authority boundary, but a ``://`` in a path is not one.
    raw_netloc = parsed.netloc
    if parsed.netloc:
        authority_start: int | None = None
        network_path = _NETWORK_PATH.match(prefix_masked)
        if network_path:
            authority_start = network_path.end()
        else:
            _, separator, rest = prefix_masked.partition("://")
            if separator:
                authority_start = len(prefix_masked) - len(rest)
        if authority_start is not None:
            raw_netloc = prefix_masked[
                authority_start : _authority_end(prefix_masked, authority_start)
            ]

    netloc = _redact_authority(raw_netloc)
    authority_changed = netloc != raw_netloc
    changed = prefix_masked != value or authority_changed

    params, params_changed = (
        _redact_pairs(parsed.params) if parsed.params else (parsed.params, False)
    )
    query, query_changed = _redact_pairs(parsed.query) if parsed.query else (parsed.query, False)
    fragment, frag_changed = (
        _redact_pairs(parsed.fragment) if parsed.fragment else (parsed.fragment, False)
    )
    changed = changed or params_changed or query_changed or frag_changed

    if not changed:
        return value

    # With no authority credential, keep the stdlib-normalized netloc used by
    # the existing query/fragment-only redaction path.
    if not authority_changed:
        netloc = parsed.netloc
    rebuilt = parsed._replace(netloc=netloc, params=params, query=query, fragment=fragment)
    result = rebuilt.geturl()
    # ``urlunsplit`` omits ``//`` when the netloc is empty and the scheme is
    # absent or not in ``uses_netloc`` (e.g. ``postgresql:///db?password=x``
    # rebuilds as ``postgresql:/db?...``), corrupting the redacted URI. Restore
    # the ``//`` the input carried: an anchored ``scheme://`` or a network-path
    # reference. A one-slash typo (``scheme:/...``) has no ``//`` to restore, and
    # a path that still starts with ``//`` (``scheme:////db``) kept stdlib's
    # normalization, so both are left alone.
    if not netloc and (
        (
            rebuilt.scheme
            and rebuilt.scheme not in uses_netloc
            and _ANCHORED_SCHEME.match(prefix_masked)
        )
        or (not rebuilt.scheme and _NETWORK_PATH.match(prefix_masked))
    ):
        head = f"{rebuilt.scheme}:" if rebuilt.scheme else ""
        if not result[len(head) :].startswith("//"):
            result = f"{head}//{result[len(head) :]}"
    return result
