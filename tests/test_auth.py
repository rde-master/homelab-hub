from argon2 import PasswordHasher

from app import auth, models


def test_first_start_creates_exactly_one_user(capsys):
    assert models.count_users() == 0

    auth.ensure_admin_created()
    assert models.count_users() == 1

    auth.ensure_admin_created()
    assert models.count_users() == 1

    captured = capsys.readouterr()
    assert "Passwort:" in captured.out


def test_authenticate_success_and_failure():
    password = "CorrectHorseBatteryStaple123"
    models.create_user("admin", PasswordHasher().hash(password))

    assert auth.authenticate("admin", password, "1.2.3.4") is not None
    assert auth.authenticate("admin", "wrong", "1.2.3.4") is None
    assert auth.authenticate("unknown", password, "1.2.3.4") is None


def test_lockout_after_max_failures():
    password = "CorrectHorseBatteryStaple123"
    models.create_user("admin", PasswordHasher().hash(password))
    ip = "9.9.9.9"

    for _ in range(auth.MAX_FAILURES):
        assert auth.authenticate("admin", "wrong", ip) is None

    assert auth.is_locked(ip) is True
    assert auth.authenticate("admin", password, ip) is None


def test_password_change_invalidates_existing_sessions():
    uid = models.create_user("admin", PasswordHasher().hash("OldPassword123456"))
    user = models.get_user(uid)
    cookie = auth.create_session_cookie(user)
    assert auth.verify_session_cookie(cookie) is not None

    auth.change_password(user, "OldPassword123456", "NewPassword1234567")

    assert auth.verify_session_cookie(cookie) is None


def test_change_password_rejects_wrong_current_password():
    uid = models.create_user("admin", PasswordHasher().hash("OldPassword123456"))
    user = models.get_user(uid)

    try:
        auth.change_password(user, "not-the-current-password", "NewPassword1234567")
        assert False, "hätte ValueError werfen müssen"
    except ValueError:
        pass
