"""The signed-in role, and whether this person may see office pay."""

from payroll.core.access import can_see_pay, visible_books
from payroll.core.labels import BOOKS
from payroll.core.settings import allowed_shops_for, role_for


def current_role():
    from app.auth import active_user
    return role_for(active_user())


def allowed_shops():
    from app.auth import active_user
    return allowed_shops_for(active_user())


def see_pay(book_or_group):
    return can_see_pay(book_or_group, current_role())


def books():
    return visible_books(BOOKS, current_role())
