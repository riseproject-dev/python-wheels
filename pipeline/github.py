# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The GitHub API, as the pipeline calls it.

Every call is an HTTP request made from here with the token of GH_TOKEN, one at
a time, through the HTTP session of the pipeline, which keeps what GitHub
answered in `http-cache.sqlite`. The orchestrator workflow keeps that file from
one tick to the next.

No answer is used without asking GitHub: a GET for which an answer is kept is
sent with the ETag of that answer in `If-None-Match` and with its
`Last-Modified` date in `If-Modified-Since`, and GitHub replies `304 Not
Modified`, with no body, when nothing changed. Such a reply does not count
against the rate limit. Every answer has an ETag and few have a date: GitHub
goes by the ETag when it gets both. An error is not kept.

The rest follows what GitHub asks of a client of its REST API:

- a request that changes something is sent at least WRITE_PAUSE seconds after
  the one before;
- after a rate limit error nothing is sent before the time GitHub gives, and
  once that is too far away every call fails without a request;
- a redirect is followed with the same method and the same body;
- the pages of a list are the ones that the `Link` header of each answer names;
- a request that failed is logged as an error and raises Error.

Every request is logged at the DEBUG level, with how GitHub answered it.

The same session asks every other server, PyPI first: see fetch(). PyPI
answers with every file of every release of a package, which is megabytes for
some, and the tick asks for every package. Only what the pipeline reads of
such an answer is kept: see trim().
"""

import datetime as dt
import functools
import hashlib
import json
import logging
import os
import time
from collections import Counter
from urllib.parse import urljoin

import requests
import requests_cache
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

API = "https://api.github.com"
# The version of the REST API that the pipeline asks for. With it, the dispatch
# of a workflow answers with the id of its run.
API_VERSION = "2026-03-10"
ACCEPT = "application/vnd.github+json"
# Tries after the first one of a request that failed for a reason that passes,
# like the 503 of a CDN whose backend is full. For GitHub: of a GET that a
# server error answered, and of any request that a rate limit error answered
# or that was redirected.
RETRIES = 3
# The JSON API of PyPI, and what the pipeline reads of a file that it lists.
PYPI = "https://pypi.org/pypi/"
PYPI_FILE = ("filename", "requires_python", "yanked", "upload_time_iso_8601")
PYPI_INFO = ("version", "package_url")
# Seconds between two requests that change something.
WRITE_PAUSE = 1
# The longest wait, in seconds, that a rate limit error can ask for. A tick
# holds the place of the next one while it waits.
MAX_WAIT = 300
# An answer of GitHub that no request asked for in that long is dropped: the
# runs and the commits that a tick asks about are new all the time.
KEPT = dt.timedelta(days=1)

RATE_HEADERS = ("X-RateLimit-Remaining", "X-RateLimit-Limit", "X-RateLimit-Resource")

log = logging.getLogger(__name__)

# The time until which GitHub wants no request, in seconds since the epoch.
_limited_until = 0.0
# When the last request that changes something was sent, on the monotonic clock.
_last_write = float("-inf")
# What usage() reports.
_usage = Counter()
_rate = {}


class Error(Exception):
    """A request to GitHub failed. The message names the request and the reason."""


class RateLimited(Error):
    """GitHub limits the rate of the requests for longer than a call can wait."""


def etag(headers, body):
    """The ETag that GitHub gives to an answer, from the headers of its request and its body.

    GitHub documents none of this. Its ETag is the SHA-256 of the Accept and
    Authorization headers of the request, each followed by a colon, and of the
    body. So the ETag of an answer changes with the token, even when the
    answer does not.
    """
    digest = hashlib.sha256()
    for name in ("Accept", "Authorization"):
        if name in headers:
            digest.update(headers[name].encode() + b":")
    digest.update(body)
    return f'"{digest.hexdigest()}"'


class Adapter(HTTPAdapter):
    """Sends the requests of the session to GitHub.

    Every run of the pipeline has a token of its own, and the ETag of an answer
    depends on the token. Asking with the ETag that another token got would
    get the whole answer again every time. So a conditional request also
    carries the ETag that the answer kept would have with the token of this
    run: GitHub replies 304 when either matches. When GitHub computes its
    ETag otherwise, neither matches and it sends the whole answer.
    """

    def __init__(self, cache, **kwargs):
        super().__init__(**kwargs)
        self.cache = cache

    def send(self, request, *args, **kwargs):
        known = request.headers.get("If-None-Match")
        kept = known and self.cache.get_response(self.cache.create_key(request))
        if kept:
            expected = etag(request.headers, kept.content)
            if expected not in known:
                request.headers["If-None-Match"] = f"{known}, {expected}"
        return super().send(request, *args, **kwargs)

    def build_response(self, req, resp):
        """Let an answer be offered again to a request with another token.

        GitHub says that its answer varies with the Authorization header, and
        the session does not keep that header, so it would never use an answer
        again. It can: the token is the one of the same App on every run, and
        GitHub is asked whether the answer still holds.
        """
        response = super().build_response(req, resp)
        varies = response.headers.get("Vary", "").split(",")
        if any(name.strip().lower() == "authorization" for name in varies):
            response.headers["Vary"] = ", ".join(
                name.strip()
                for name in varies
                if name.strip().lower() != "authorization"
            )
        return response


def trim(response, **_):
    """Keep of an answer of the JSON API of PyPI only what the pipeline reads.

    It is the hook of the session for every response, and it runs before the
    response is kept: `http-cache.sqlite` gets the short form, with the ETag
    of the whole answer, and PyPI replies `304 Not Modified` to that ETag for
    as long as the whole answer is the same. Of each file of each release
    the names of PYPI_FILE are kept, and the names of PYPI_INFO of the
    package. Any other response is left as it is.
    """
    if (
        response.status_code != 200
        or not response.url.startswith(PYPI)
        or getattr(response, "from_cache", False)
    ):
        return response
    try:
        data = response.json()
        kept = {"info": {name: data["info"].get(name) for name in PYPI_INFO}}
        if "releases" in data:
            kept["releases"] = {
                version: [{name: file.get(name) for name in PYPI_FILE} for file in files]
                for version, files in data["releases"].items()
            }
        if "urls" in data:
            kept["urls"] = [
                {name: file.get(name) for name in PYPI_FILE} for file in data["urls"]
            ]
    except (ValueError, KeyError, AttributeError, TypeError):
        return response
    response._content = json.dumps(kept, separators=(",", ":")).encode()
    return response


def fetch(url):
    """The response of a server other than the GitHub API to a GET of url.

    A failed request or an error status raises an OSError. The request is
    logged at the DEBUG level with its answer. Nothing is sent for a response
    that is still fresh, and a response that is no longer fresh is asked for
    again with its ETag.
    """
    try:
        response = session().get(url, timeout=30)
    except OSError as error:
        log.debug("GET %s: %s", url, error)
        raise
    if not response.from_cache:
        answer = f"{response.status_code} {response.reason}"
    elif getattr(response, "revalidated", False):
        answer = "304 Not Modified"
    else:
        answer = "not sent, the response kept is still fresh"
    log.debug("GET %s: %s", url, answer)
    response.raise_for_status()
    return response


@functools.cache
def session():
    """The HTTP session of the pipeline, which keeps its responses in `http-cache.sqlite`.

    A response is served from the file for as long as the Cache-Control header
    of its server allows. After that it is asked for again with its ETag, and
    the server answers with no body when nothing changed. Only a successful
    response is kept: a package that an index does not have is asked for
    every time. A request to the GitHub API is asked for again every time,
    whatever GitHub allows: see send().

    A request that gets no answer, or the answer of a server that is
    overloaded, is made again a few times before it fails. A request that
    changes something on GitHub is made again only when it did not reach
    GitHub, and send() handles its rate limit errors.
    """
    cached = requests_cache.CachedSession(
        "http-cache", cache_control=True, expire_after=requests_cache.EXPIRE_IMMEDIATELY
    )
    # The second try is immediate, the next ones wait 4 and 8 seconds.
    retries = Retry(
        total=RETRIES, backoff_factor=2, status_forcelist=(429, 500, 502, 503, 504)
    )
    cached.mount("https://", HTTPAdapter(max_retries=retries))
    cached.mount("http://", HTTPAdapter(max_retries=retries))
    retries = Retry(
        total=RETRIES,
        backoff_factor=2,
        status_forcelist=(500, 502, 503, 504),
        allowed_methods=("GET",),
    )
    cached.mount(f"{API}/", Adapter(cached.cache, max_retries=retries))
    cached.hooks["response"].append(trim)
    # What no tick asked for in a month is dropped, so the file stays small,
    # and an answer of GitHub after KEPT.
    cached.cache.delete(older_than=dt.timedelta(days=30))
    stale = [
        response.cache_key
        for response in cached.cache.filter(valid=False, expired=False, older_than=KEPT)
        if response.url.startswith(API)
    ]
    if stale:
        cached.cache.delete(*stale)
    return cached


def token():
    value = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not value:
        raise SystemExit(
            "GH_TOKEN must hold a token for the GitHub API, like the one that `gh auth token` prints"
        )
    return value


def wait_asked(response, attempt):
    """The seconds that GitHub asks to wait after a rate limit error, or None for any other response."""
    if response.status_code not in (403, 429):
        return None
    headers = response.headers
    if headers.get("Retry-After", "").isdigit():
        return int(headers["Retry-After"])
    if headers.get("X-RateLimit-Remaining") == "0":
        reset = headers.get("X-RateLimit-Reset", "")
        return max(int(reset) - time.time(), 0) + 1 if reset.isdigit() else 60
    # A secondary rate limit that gives no time: a minute, then twice as long
    # after each try.
    if response.status_code == 429 or "rate limit" in response.text.lower():
        return 60 * 2**attempt
    return None


def failure(method, url, reason):
    """Log a failed request and return the Error to raise."""
    message = f"GitHub: {method} {url}: {reason}"
    log.error(message)
    return Error(message)


def send(method, url, body=None):
    """Send one request and return its response. A request that fails raises Error.

    Every try is logged with its answer, which is `304 Not Modified` when the
    answer that was kept still holds.
    """
    global _limited_until, _last_write
    headers = {
        "Accept": ACCEPT,
        "Authorization": f"Bearer {token()}",
        "X-GitHub-Api-Version": API_VERSION,
    }
    write = method != "GET"
    for attempt in range(RETRIES + 1):
        if time.time() < _limited_until:
            raise RateLimited(f"GitHub: {method} {url}: not sent, the rate is limited")
        if write:
            time.sleep(max(_last_write + WRITE_PAUSE - time.monotonic(), 0))
        try:
            response = session().request(
                method,
                url,
                json=body,
                headers=headers,
                timeout=30,
                # GitHub is asked whether the answer kept still holds, even
                # while its Cache-Control header says that it is fresh.
                refresh=not write,
                # requests would repeat a redirected POST as a GET.
                allow_redirects=not write,
            )
        except requests.RequestException as error:
            raise failure(method, url, error) from error
        finally:
            if write:
                _last_write = time.monotonic()
        kept = getattr(response, "from_cache", False)
        answer = f"{response.status_code} {response.reason}"
        given = response.headers.get("ETag", "").removeprefix("W/")
        if kept:
            answer = "304 Not Modified"
        elif response.ok and given and given != etag(headers, response.content):
            _usage["other ETag"] += 1
            answer += ", with another ETag than the one computed"
        log.debug("GitHub: %s %s: %s", method, url, answer)
        _usage["requests"] += 1
        _usage["not modified"] += kept
        if "X-RateLimit-Remaining" in response.headers:
            _rate.update((name, response.headers.get(name)) for name in RATE_HEADERS)
        if write and response.is_redirect:
            url = urljoin(url, response.headers["Location"])
            continue
        wait = wait_asked(response, attempt)
        if wait is None:
            break
        if attempt == RETRIES or wait > MAX_WAIT:
            _limited_until = time.time() + wait
            message = (
                f"GitHub: {method} {url}: the rate is limited for {wait:.0f} seconds"
            )
            log.error(message)
            raise RateLimited(message)
        log.warning("GitHub limits the rate: waiting %.0f seconds", wait)
        time.sleep(wait)
    if not response.ok:
        try:
            reason = response.json()["message"]
        except (ValueError, KeyError, TypeError):
            reason = response.reason
        raise failure(method, url, f"{response.status_code} {reason}")
    return response


def call(method, path, **fields):
    """Call the REST API and return the decoded response, None when it has no body."""
    response = send(method, f"{API}/{path}", fields or None)
    return response.json() if response.content.strip() else None


def get(path):
    return call("GET", path)


def get_all(path, key=None):
    """Every item of a paginated list. `key` names the list in a wrapped response."""
    items, url = [], f"{API}/{path}"
    while url:
        response = send("GET", url)
        page = response.json()
        items += page[key] if key else page
        url = response.links.get("next", {}).get("url")
    return items


def post(path, **fields):
    return call("POST", path, **fields)


def put(path, **fields):
    return call("PUT", path, **fields)


def patch(path, **fields):
    return call("PATCH", path, **fields)


def graphql(query, **variables):
    """Run a query of the GraphQL API and return its data. An error in the response raises Error."""
    url = f"{API}/graphql"
    response = send("POST", url, {"query": query, "variables": variables}).json()
    if response.get("errors"):
        reasons = "; ".join(error.get("message", "") for error in response["errors"])
        raise failure("POST", url, reasons)
    return response["data"]


def usage():
    """One line on the requests of this run, for the log."""
    line = (
        f"GitHub API: {_usage['requests']} requests, "
        f"{_usage['not modified']} answered `304 Not Modified`"
    )
    if all(_rate.get(name) for name in RATE_HEADERS):
        remaining, limit, resource = (_rate[name] for name in RATE_HEADERS)
        line += f", {remaining} of {limit} left in the rate limit of `{resource}`"
    if _usage["other ETag"]:
        line += (
            f". {_usage['other ETag']} answers have an ETag that is not the one "
            "computed here: a run with another token gets them whole again"
        )
    return line
