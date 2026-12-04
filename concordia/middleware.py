from django.conf import settings
from django.contrib.auth import logout
from django.core import signing
from maintenance_mode.http import get_maintenance_response
from maintenance_mode.middleware import (
    MaintenanceModeMiddleware as BaseMaintenanceModeMiddleware,
)

from concordia.logging import ConcordiaLogger
from concordia.models import SESSION_VERSION_KEY, user_session_version

from .maintenance import need_maintenance_response

structured_logger = ConcordiaLogger.get_logger(__name__)


class MaintenanceModeMiddleware(BaseMaintenanceModeMiddleware):
    def process_request(self, request):
        if need_maintenance_response(request):
            return get_maintenance_response(request)
        return None


# n.b. Locking an account does not revoke this cookie at the edge. It only
# skips bot challenges and grants no access; Django rejects locked users in
# EmailOrUsernameModelBackend.get_user(). The cookie is deleted on the user's
# next request that reaches Django.
class CloudflareAuthStatusMiddleware:
    """
    Set signed cookies for authenticated users to expedite bot-filtering.

    Validates and sets an HMAC-signed cookie on HTTP responses for authenticated,
    non-anonymous users. Allows Cloudflare Edge WAF rules to bypass challenges
    for verified users while checking signatures in Django before database access.
    """

    SIGNING_SALT = "concordia.cloudflare.auth_status"

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        return self.process_response(request, response)

    @property
    def cookie_name(self):
        """
        Return the configured Cloudflare authentication cookie name.

        :return: Dynamic or default cookie name.
        :rtype: str
        """
        return getattr(settings, "CLOUDFLARE_AUTH_STATUS_COOKIE_NAME", "_cf_acc_status")

    @property
    def cookie_age(self):
        """Return the maximum age in seconds for the authentication cookie.

        :return: Cookie max age in seconds.
        :rtype: int
        """
        return getattr(settings, "CLOUDFLARE_AUTH_STATUS_COOKIE_AGE", 86400 * 7)

    def process_response(self, request, response):
        """Verify request signature and attach or clear the edge bypass cookie.

        If the user is authenticated, inspects the incoming signed cookie.
        Re-issues a signed cookie if missing or invalid, or deletes the cookie
        if the request is unauthenticated or logged out.

        :param request: Incoming HTTP request object.
        :type request: django.http.HttpRequest
        :param response: Outgoing HTTP response object.
        :type response: django.http.HttpResponse
        :return: Modified HTTP response object with updated cookie headers.
        :rtype: django.http.HttpResponse
        """
        user = getattr(request, "user", None)
        is_authenticated = bool(
            user and user.is_authenticated and not user.is_anonymous
        )
        current_cookie_name = self.cookie_name
        cookie_present = current_cookie_name in request.COOKIES

        if is_authenticated:
            valid = False

            if cookie_present:
                try:
                    data = signing.loads(
                        request.COOKIES[current_cookie_name],
                        salt=self.SIGNING_SALT,
                        max_age=self.cookie_age,
                    )
                    if isinstance(data, dict) and data.get("uid") == user.pk:
                        valid = True
                    else:
                        structured_logger.warning(
                            "Cloudflare auth cookie payload is corrupt or invalid.",
                            event_code="cloudflare_auth_cookie_corrupt_payload",
                            reason="Payload is not a dict or missing user ID.",
                            reason_code="invalid_payload_structure",
                            user=user,
                        )
                except signing.SignatureExpired:
                    structured_logger.info(
                        "Cloudflare auth cookie expired.",
                        event_code="cloudflare_auth_cookie_expired",
                        reason="Signature max_age exceeded.",
                        reason_code="signature_expired",
                        user=user,
                    )
                except signing.BadSignature:
                    structured_logger.warning(
                        "Cloudflare auth cookie failed signature validation.",
                        event_code="cloudflare_auth_cookie_bad_signature",
                        reason="HMAC signature did not match.",
                        reason_code="signature_mismatch",
                        user=user,
                    )
            # Re-issue or set fresh signed cookie if invalid, missing, or expired
            if not valid:
                signed_value = signing.dumps({"uid": user.pk}, salt=self.SIGNING_SALT)
                response.set_cookie(
                    current_cookie_name,
                    value=signed_value,
                    max_age=self.cookie_age,
                    httponly=True,
                    secure=not settings.DEBUG,
                    samesite="Lax",
                )
        elif cookie_present:
            # Delete bypass cookie if request is anonymous or logged-out
            response.delete_cookie(current_cookie_name)

        return response


class AccountSessionVersionMiddleware:
    """
    Log out sessions created before the account was last locked.

    Compares the version stored at login with the account's current
    ``session_version``. A mismatch means the account was locked since the
    session began, so the session is flushed even after an unlock.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            stored = request.session.get(SESSION_VERSION_KEY, 0)
            if stored != user_session_version(user):
                logout(request)
        return self.get_response(request)
