"""The connection test of a model provider: what went wrong, in plain words."""

import re
import socket
import ssl
from urllib.parse import urlsplit

import httpx

from .diagnostics import public_text
from .headers import expand_headers
from .service import provider_timeout

PROTOCOLS = {'chat': 'OpenAI-compatible Chat Completions', 'responses': 'OpenAI Responses',
             'anthropic': 'Anthropic Messages (Claude)'}
NO_CREDIT = re.compile(r'(?i)insufficient_quota|credit|billing|payment|exceeded your current quota')
UNKNOWN_HOST = re.compile(r'(?i)name or service not known|name resolution|nodename nor servname|no address associated')


def _provider_text(exc, secret_values):
    """The provider's own short message without the key, header values or a masked key; markup is not a message."""
    body = getattr(exc, 'body', None)
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            body = exc.response.json()
        except (ValueError, httpx.ResponseNotRead):
            body = None
    while isinstance(body, dict):
        body = body.get('error') or body.get('message') or body.get('detail')
    if not isinstance(body, str) or body.lstrip().startswith('<'):
        return ''
    for value in sorted(filter(None, secret_values), key=len, reverse=True):
        body = body.replace(value, '[redacted]')
    return public_text(re.sub(r'\S*\*{3,}\S*', '[redacted]', body), 300)


def explain(exc, provider, store, model_id=''):
    """One or two sentences for the administrator; never contains the key or a header value."""
    chain = []
    while exc is not None and exc not in chain:
        chain.append(exc)
        exc = exc.__cause__ or exc.__context__
    url = urlsplit(provider['base_url'])
    host = url.hostname + (f':{url.port}' if url.port else '')
    protocol = PROTOCOLS[provider['protocol']]
    path = (f'Check the protocol ({protocol}) and the base URL'
            + ('.' if url.path.rstrip('/').endswith('/v1') else ', which usually ends in /v1.'))
    status = next((code for e in chain if type(code := getattr(e, 'status_code', None)) is int
                   or type(code := getattr(getattr(e, 'response', None), 'status_code', None)) is int), None)
    if status is not None:
        headers = store.open(provider['extra_headers']) if provider.get('extra_headers') else {}
        secret_values = [store.open(provider['api_key']), *headers.values(), *expand_headers(headers).values()]
        text = next((found for e in chain if (found := _provider_text(e, secret_values))), '')
        raw = ' '.join(str(getattr(e, 'body', '')) for e in chain) + text
        if status == 402 or status in {400, 403, 429} and NO_CREDIT.search(raw):
            reason = 'The account has no credit or its quota is used up. Check billing at the provider.'
        elif status == 401:
            reason = 'The provider rejected the API key. Check that it is complete, still valid and belongs to this service.'
        elif status == 403:
            reason = 'The key is known but has no access. Check its permissions and whether it may use this model.'
        elif status in {400, 404} and model_id and re.search(r'(?i)model', text) and re.search(
                r'(?i)not.{0,5}found|not exist|unknown|invalid model|no such|^model:|not a valid', text):
            reason = f'The model {model_id} was not found. Pick one with Discover models or check the spelling.'
        elif status in {404, 405}:
            reason = f'The server answered, but there is nothing at this path (HTTP {status}). {path}'
        elif status == 429:
            reason = 'The rate limit is reached. Wait a moment and test again.'
        elif 300 <= status < 400:
            reason = 'The address redirects to another one. Enter the final address; redirects are not followed.'
        elif status >= 500:
            reason = f'The provider has a problem of its own or is overloaded (HTTP {status}). Try again later.'
        else:
            reason = f'The provider refused the request (HTTP {status}). Check the model, its tool support and the protocol.'
        return reason + (f' Provider: “{text}”' if text else '')
    texts = ' '.join(str(e) for e in chain)
    # By name: the OpenAI SDK raises the errors of httpx2, the Anthropic SDK and the hub those of httpx.
    kinds = {cls.__name__ for e in chain for cls in type(e).__mro__}
    certificate = next((e for e in chain if isinstance(e, ssl.SSLCertVerificationError)), None)
    if certificate or 'CERTIFICATE_VERIFY_FAILED' in texts:
        why = getattr(certificate, 'verify_message', '')
        return f'The certificate of {host} is not trusted{f" ({why})" if why else ""}. Use a valid certificate and the name it was issued for.'
    if any(isinstance(e, ssl.SSLError) for e in chain) or '[SSL' in texts:
        return f'No secure connection to {host}: the server may speak plain HTTP. Check http:// or https:// and the port.'
    if any(isinstance(e, socket.gaierror) for e in chain) or UNKNOWN_HOST.search(texts):
        return f'The name {url.hostname} was not found. Check its spelling and that the hub’s server can resolve it.'
    if 'ConnectTimeout' in kinds:
        return f'No connection to {host}: the server did not respond. Check the address, the port and the firewall.'
    if kinds & {'TimeoutException', 'TimeoutError'}:
        return (f'No complete answer within {provider_timeout(provider)} seconds. '
                'A slow or still loading model needs a higher request timeout.')
    if 'ConnectError' in kinds:
        return (f'Nothing answers at {host}. Check the address and port and that the server is running. '
                'If the hub runs in a container, localhost means that container.')
    if 'TransportError' in kinds:
        return f'The connection to {host} broke off before an answer was complete. Check http:// or https:// and the port.'
    if 'UsageLimitExceeded' in kinds:
        return 'The model kept calling the test tool wrongly. Choose a model with tool calling.'
    return f'The server answered, but not in the form this protocol uses. {path}'
