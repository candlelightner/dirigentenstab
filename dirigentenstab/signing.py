"""Signed CloudStack API requests. Standard library only: the native installer uses it before any package exists."""
import base64
import hashlib
import hmac
from datetime import datetime, timedelta, timezone
from urllib.parse import quote


def sign(params, credentials, now=None):
    """The parameters to POST: `params` plus key, expiry and signature.

    HMAC-SHA1 is the only algorithm CloudStack 4.23 accepts (ApiServer.verifyRequest computes nothing else).
    Signature version 3 is its strongest form: the signature also covers an expiry, so a captured request goes stale.
    """
    # CloudStack can refuse an expiry more than 15 minutes ahead; 10 leaves room for clocks that differ.
    expires = (now or datetime.now(timezone.utc)) + timedelta(minutes=10)
    signed = {name: str(value) for name, value in params.items()} | {
        'apikey': credentials['apikey'], 'signatureversion': '3', 'expires': expires.strftime('%Y-%m-%dT%H:%M:%SZ')}
    # CloudStack sorts the names as sent and encodes values like Java's URLEncoder, but a space as %20.
    query = '&'.join(name + '=' + quote(signed[name], safe='*').replace('~', '%7E') for name in sorted(signed)).lower()
    digest = hmac.new(credentials['secretkey'].encode(), query.encode(), hashlib.sha1).digest()
    return signed | {'signature': base64.b64encode(digest).decode()}
