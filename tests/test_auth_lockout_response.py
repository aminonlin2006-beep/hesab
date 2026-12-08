"""CodeRabbit PR #3 finding 7: a locked-out login must not validate the
bound form. Before the fix, rendering form.non_field_errors ran
AuthenticationForm.clean() (a credential check) and showed the
invalid-login error next to the lockout message — even when the submitted
password was correct.
"""

import pytest
from django.urls import reverse

from apps.core.auth_security import login_is_locked
from apps.core.models import AuditEvent
from apps.core.permissions import ROLE_MANAGER

LOCKOUT_MSG = "تلاش‌های ورود بیش از حد"
INVALID_LOGIN_MSG = "لطفا نام کاربری و گذرواژه‌ای قابل قبول وارد کنید"


def _fail_five_times(client, username):
    for n in range(5):
        response = client.post(
            reverse("core:login"),
            {"username": username, "password": f"not-a-password-{n}"},
            REMOTE_ADDR=f"192.0.2.{30 + n}",
        )
        assert response.status_code == 200
    assert login_is_locked(username, "192.0.2.99")


@pytest.mark.django_db(transaction=True)
def test_locked_response_shows_only_the_lockout_message(client):
    _fail_five_times(client, "lockresp-fake-user")
    blocked = client.post(
        reverse("core:login"),
        {"username": "lockresp-fake-user", "password": "another-never-log"},
        REMOTE_ADDR="192.0.2.99",
    )
    assert blocked.status_code == 200
    html = blocked.content.decode()
    assert LOCKOUT_MSG in html
    assert INVALID_LOGIN_MSG not in html
    assert AuditEvent.objects.filter(event_type="login_locked").exists()


@pytest.mark.django_db(transaction=True)
def test_locked_response_with_correct_password_still_only_lockout(client, make_member):
    make_member("lockresp_real", ROLE_MANAGER, password="StrongPass123!")
    _fail_five_times(client, "lockresp_real")
    blocked = client.post(
        reverse("core:login"),
        {"username": "lockresp_real", "password": "StrongPass123!"},
        REMOTE_ADDR="192.0.2.99",
    )
    assert blocked.status_code == 200
    html = blocked.content.decode()
    assert LOCKOUT_MSG in html
    assert INVALID_LOGIN_MSG not in html
    assert "_auth_user_id" not in client.session
