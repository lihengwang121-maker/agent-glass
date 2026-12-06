"""Account queries use fresh Windows proxy settings, never an inherited route."""
import os
import urllib.parse
import urllib.request


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urllib.parse.urlsplit(url)
    scheme = (parts.scheme or '').lower()
    host = (parts.hostname or '').lower()
    port = parts.port
    if port is None:
        port = 443 if scheme == 'https' else (80 if scheme == 'http' else None)
    return (scheme, host, port)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Strip credentials when a redirect crosses scheme/host/port boundaries."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is None:
            return None
        if _origin(req.full_url) != _origin(redirected.full_url):
            for header_map in (redirected.headers, redirected.unredirected_hdrs):
                for key in list(header_map):
                    if key.lower() in ('authorization', 'proxy-authorization', 'cookie'):
                        header_map.pop(key, None)
        return redirected


def system_proxies():
    # urlopen's global opener caches ProxyHandler; getproxies() also prioritizes
    # inherited *_PROXY variables over ProxyEnable. Neither reflects a toggle.
    if os.name=='nt':
        return urllib.request.getproxies_registry()
    return urllib.request.getproxies()


def urlopen(request,timeout,*,direct=False):
    opener=urllib.request.build_opener(
        urllib.request.ProxyHandler({} if direct else system_proxies()),
        _SafeRedirectHandler(),
    )
    return opener.open(request,timeout=timeout)


def codex_environment():
    env=os.environ.copy()
    proxies=system_proxies()
    for key in ('http_proxy','https_proxy','all_proxy','HTTP_PROXY','HTTPS_PROXY','ALL_PROXY'):
        value=proxies.get(key.lower().removesuffix('_proxy'),'')
        env[key]=value
    # Existing empty values intentionally override dotenv's stale proxy values.
    # Only this child gets these variables; no global environment/registry edits.
    bypass='localhost,127.0.0.1,::1' if proxies else '*'
    env['NO_PROXY']=env['no_proxy']=bypass
    return env
