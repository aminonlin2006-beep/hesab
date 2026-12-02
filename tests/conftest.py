"""Shared pytest fixtures for Hesabb PostgreSQL tests."""

import pytest

from apps.core.models import Business, BusinessMembership, Role, User
from apps.core.permissions import (
    ROLE_ACCOUNTANT,
    ROLE_MANAGER,
    ROLE_OPERATOR,
    ROLE_VIEWER,
)


@pytest.fixture
def roles(db):
    return Role.ensure_defaults()


@pytest.fixture
def business(db):
    return Business.objects.create(
        name="فروشگاه نمونه تندر",
        code="tondar-sample",
    )


@pytest.fixture
def make_member(db, roles, business):
    def _factory(username: str, role_code: str, *, password: str = "StrongPass123!"):
        user = User.objects.create_user(
            username=username,
            password=password,
            display_name=username,
        )
        BusinessMembership.objects.create(
            business=business,
            user=user,
            role=roles[role_code],
            is_active=True,
        )
        return user

    return _factory


@pytest.fixture
def manager_user(make_member):
    return make_member("mgr_ali", ROLE_MANAGER)


@pytest.fixture
def accountant_user(make_member):
    return make_member("acc_sara", ROLE_ACCOUNTANT)


@pytest.fixture
def operator_user(make_member):
    return make_member("op_reza", ROLE_OPERATOR)


@pytest.fixture
def viewer_user(make_member):
    return make_member("view_neda", ROLE_VIEWER)


@pytest.fixture(autouse=True)
def _auto_check_integrity(request):
    """Verify Fix-00 financial invariants for every Business after each DB test."""
    yield
    if request.node.get_closest_marker("skip_integrity") is not None:
        return
    has_db = (
        request.node.get_closest_marker("django_db") is not None
        or "db" in request.fixturenames
        or "transactional_db" in request.fixturenames
    )
    if not has_db:
        return

    from apps.reporting.integrity import check_integrity

    all_errors: list[str] = []
    for biz in Business.objects.all().order_by("id"):
        errs = check_integrity(biz)
        if errs:
            all_errors.extend(f"[{biz.code}] {e}" for e in errs)
    if all_errors:
        pytest.fail("Fix-00 check_integrity failed:\n" + "\n".join(all_errors))
