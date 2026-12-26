"""The only signed CloudStack API transport."""
import asyncio
from contextvars import ContextVar
from http.cookiejar import CookieJar, DefaultCookiePolicy
import ipaddress
import json
import re
import time
from uuid import UUID

import httpx

from .signing import sign

UNREACHABLE = 'CloudStack rejected the operation or could not be reached'


class CloudError(RuntimeError):
    def __init__(self, message, *, rejected=False, operation_id=None, public_detail=None, job_id=None):
        super().__init__(message)
        self.rejected = rejected
        self.operation_id = operation_id
        self.public_detail = public_detail
        self.job_id = job_id


AUTH_PARAMS = frozenset({'apikey', 'secretkey', 'signature', 'signatureversion', 'sessionkey',
                         'expires', 'command', 'response'})
SENSITIVE_FIELD = re.compile(r'(?i)(password|secret|private.?key|api.?key|sessionkey|cookie|token|userdata)')
TOKEN_COUNT = re.compile(r'^(?:input|output|cache_write|cache_read|input_audio|cache_audio_read|output_audio|prompt_cache_hit|prompt_cache_miss|reasoning|estimated|usable)_tokens$')
NAME = re.compile(r'^[a-z][a-zA-Z0-9]{1,80}$')
PARAM_NAME = re.compile(r'^[a-z][a-z0-9]*(?:\[\d{1,3}\]\.[a-z][a-z0-9]*)?$')

def redact(value, secrets=()):
    ordered = sorted((s for s in secrets if s and len(s) >= 8), key=len, reverse=True)

    def walk(item):
        if isinstance(item, dict):
            return {k: v if TOKEN_COUNT.fullmatch(str(k)) and type(v) is int and v >= 0
                    or k == 'data' and item.get('kind') == 'binary'  # base64 image payload: redaction must not corrupt it
                    else '[redacted]' if SENSITIVE_FIELD.search(str(k)) else walk(v)
                    for k, v in item.items()}
        if isinstance(item, list):
            return [walk(entry) for entry in item]
        if isinstance(item, tuple):
            return tuple(walk(entry) for entry in item)
        if isinstance(item, str):
            for secret in ordered:
                item = item.replace(secret, '[redacted]')
            item = re.sub(r'-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----',
                          '[redacted private key]', item, flags=re.S)
        return item

    return walk(value)


def error_detail(detail, params, secrets=()):
    hidden = [*secrets, *(str(value) for key, value in params.items()
              if SENSITIVE_FIELD.search(key) or len(str(value)) > 64)]
    detail = str(detail)
    for value in sorted(set(hidden), key=len, reverse=True):
        if value:
            detail = detail.replace(value, '[redacted]')
    return ' '.join(str(redact(detail)).split())[:400]


def validate(metadata: dict | None, params: dict):
    if not isinstance(params, dict) or len(params) > 128:
        raise ValueError('Parameters must be an object with at most 128 entries')
    specifications = {p['name']: p for p in (metadata or {}).get('params', [])}
    provided = {key.split('[')[0] for key in params if isinstance(key, str)}
    for spec in specifications.values():
        if spec.get('required') and spec['name'] not in provided:
            raise ValueError(f"Missing required parameter: {spec['name']}")
    for key, value in params.items():
        if not isinstance(key, str) or not PARAM_NAME.fullmatch(key):
            raise ValueError('Invalid parameter name')
        base = key.split('[')[0]
        if base in AUTH_PARAMS:
            raise ValueError('CloudStack authentication is selected by the server')
        if metadata is not None and base not in specifications:
            raise ValueError(f'Unknown CloudStack parameter: {base}')
        spec = specifications.get(base, {})
        kind = spec.get('type', 'string').lower()
        nested = '[' in key
        if metadata is not None and nested and kind not in {'map', 'object'}:
            raise ValueError(f'Parameter is not a map: {base}')
        if value is None or isinstance(value, (dict, list)):
            raise ValueError('Use scalar values, comma-separated lists, or indexed map parameters')
        if not nested:
            if kind in {'boolean', 'bool'} and not isinstance(value, bool):
                raise ValueError(f'Expected boolean: {key}')
            if kind in {'integer', 'long', 'short', 'byte'} and (type(value) is not int):
                raise ValueError(f'Expected integer: {key}')
            if kind in {'number', 'float', 'double'} and (type(value) not in {int, float}):
                raise ValueError(f'Expected number: {key}')
            if kind == 'uuid':
                UUID(str(value))
            if kind == 'ipaddress':
                ipaddress.ip_address(value)
        text = str(value)
        # API clients read @file and quoted @file as local files. This one never does, and models must not rely on it.
        if text.lstrip('"').startswith('@') or '\x00' in text or len(text) > 65536:
            raise ValueError('File references, NULs and oversized values are forbidden')
        # Other paths/URLs are literal remote API values; CloudStack authorizes their use.


JOB_HOOK = ContextVar('cloud_job_hook', default=None)


async def job_status(call, job_id, deadline):
    """One job status, asked again with growing pauses until the deadline. Only the query is ever repeated."""
    pause = 2
    while True:
        try:
            return await call('queryAsyncJobResult', {'jobid': job_id})
        except PermissionError:
            raise
        except (CloudError, TimeoutError, OSError) as exc:
            if getattr(exc, 'rejected', False) or time.monotonic() + pause >= deadline:
                raise
        await asyncio.sleep(pause)
        pause = min(pause * 2, 30)


async def wait_for_job(call, result, detail_for):
    if result.get('jobid'):
        job_id = result['jobid']
        if hook := JOB_HOOK.get():
            hook(job_id)
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            try:
                job = await job_status(call, job_id, deadline)
            except (CloudError, TimeoutError, OSError):
                raise CloudError(f'CloudStack job status unavailable; job ID {job_id}. '
                                 'Check status before retrying', job_id=job_id) from None
            if job.get('jobstatus') == 1:
                return job.get('jobresult', {})
            if job.get('jobstatus') == 2:
                failure = job.get('jobresult')
                if not isinstance(failure, dict):
                    failure = {}
                detail = detail_for(failure.get('errortext', 'Native operation rejected'))
                raise CloudError(f"CloudStack asynchronous operation failed ({failure.get('errorcode', 'unknown')}): "
                                 f'{detail}; job ID {job_id}', public_detail=f'{detail}; job ID {job_id}'[:500],
                                 job_id=job_id)
            await asyncio.sleep(2)
        raise CloudError(f'CloudStack job remains pending; job ID {job_id}. Check status before retrying', job_id=job_id)
    return result


class Cloud:
    """Signed CloudStack API calls with one account's key pair."""

    def __init__(self, settings, credentials):
        self.settings = settings
        self.credentials = credentials
        self._catalogue_lock = asyncio.Lock()
        self._metadata = None
        self._metadata_time = 0
        self._limit = asyncio.Semaphore(4)
        self._http = None
        self._busy = 0

    def _error_detail(self, detail, params):
        return error_detail(detail, params, self.credentials.values())

    async def close(self):
        """Close the idle connections; a later call opens new ones. A request under way is never cut off: its answer
        would be lost, so then everything stays open."""
        if self._http and not self._busy:
            client, self._http = self._http, None
            await client.aclose()

    async def _post(self, params, max_bytes):
        """The body of one signed POST. Nothing here repeats a request: a lost answer can hide an applied change."""
        if self._http is None:
            # Connections and their bounds belong to this key pair alone. The API needs no cookies, so none are kept.
            # Idle connections close well before CloudStack drops them (30 s), or a change could be sent into a dead one.
            self._http = httpx.AsyncClient(
                timeout=60, follow_redirects=False, headers={'Accept-Encoding': 'identity'},
                cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])),
                limits=httpx.Limits(max_connections=4, max_keepalive_connections=2, keepalive_expiry=5))
        chunks, size = [], 0
        async with asyncio.timeout(90):
            try:
                async with self._http.stream('POST', self.settings.cloudstack_url,
                                             data=sign(params, self.credentials)) as response:
                    async for chunk in response.aiter_bytes(16384):
                        size += len(chunk)
                        if size > max_bytes:
                            raise CloudError('CloudStack response exceeded its size limit; narrow the query')
                        chunks.append(chunk)
            except httpx.HTTPError:
                raise CloudError(UNREACHABLE) from None
        return b''.join(chunks), response.is_success

    async def raw(self, command, params=None):
        if not isinstance(command, str) or not NAME.fullmatch(command):
            raise ValueError('Invalid CloudStack command')
        request = {'command': command, 'response': 'json'}
        for key, value in (params or {}).items():
            if not isinstance(key, str) or not PARAM_NAME.fullmatch(key):
                raise ValueError('Invalid parameter')
            if key.split('[')[0].lower() in AUTH_PARAMS:
                raise ValueError('CloudStack authentication is selected by the server')
            if key == 'filepath':
                raise ValueError('Local file uploads are forbidden')
            text = str(value).lower() if isinstance(value, bool) else str(value)
            if text.lstrip('"').startswith('@') or '\x00' in text:
                raise ValueError('Local file inputs are forbidden')
            request[key] = text
        if not all(isinstance(self.credentials[name], str) for name in ('apikey', 'secretkey')):
            raise ValueError('Invalid credential record')
        async with self._limit:
            self._busy += 1
            try:
                data, success = await self._post(request, 16 * 1024 * 1024 if command == 'listApis' else 4 * 1024 * 1024)
            finally:
                self._busy -= 1
        try:
            result = json.loads(data)
        except (ValueError, UnicodeError):
            raise CloudError('CloudStack returned an invalid response' if success else UNREACHABLE) from None
        if isinstance(result, dict) and 'errorresponse' in result:
            result = result['errorresponse']
        if isinstance(result, dict) and len(result) == 1:
            key = next(iter(result))
            if key.lower().endswith('response'):
                result = result[key]
        if not isinstance(result, dict):
            raise CloudError('Unexpected CloudStack response')
        if 'errorcode' in result:
            code = str(result['errorcode'])
            detail = self._error_detail(result.get('errortext', ''), params or {})
            raise CloudError(f'CloudStack error {code}: {detail}',
                             rejected=code in {'400', '401', '403', '431', '435', '436', '531', '535'},
                             public_detail=detail)
        if not success:  # an error page without CloudStack's own error, for example from a proxy, decides nothing
            raise CloudError(UNREACHABLE)
        return result

    async def catalogue(self, *, refresh=False):
        async with self._catalogue_lock:
            if refresh or self._metadata is None or time.monotonic() - self._metadata_time > 300:
                response = await self.raw('listApis')
                self._metadata = {api['name']: api for api in response.get('api', [])}
                self._metadata_time = time.monotonic()
        return self._metadata

    async def execute(self, command, params):
        if not isinstance(command, str) or not NAME.fullmatch(command):
            raise ValueError('Invalid CloudStack command')
        cached = self._metadata is not None and time.monotonic() - self._metadata_time <= 300
        try:
            metadata = (await self.catalogue()).get(command)
            if not metadata and cached:
                metadata = (await self.catalogue(refresh=True)).get(command)
        except CloudError:
            metadata = None
        # Discovery validates inputs, never authorization: send the caller's signed request.
        validate(metadata, params)
        try:
            result = await self.raw(command, params)
        except CloudError as exc:
            if exc.rejected:
                self._metadata = None
            raise
        return await wait_for_job(self.raw, result, lambda detail: self._error_detail(detail, params))
