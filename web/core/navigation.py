from urllib.parse import urlencode

from django.utils.http import url_has_allowed_host_and_scheme


def safe_next_url(request):
    """Return the ?next= target only if it is a relative URL on this site."""
    url = request.POST.get('next') or request.GET.get('next') or ''
    if url.startswith('/') and url_has_allowed_host_and_scheme(
        url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return url
    return ''


def with_next(url, next_url):
    if not next_url:
        return url
    sep = '&' if '?' in url else '?'
    return f'{url}{sep}{urlencode({"next": next_url})}'
