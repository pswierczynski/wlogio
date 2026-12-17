"""Wspólne fixtures: aplikacja na SQLite w pamięci i fabryki kont.

Dane tworzymy w krótkich blokach `app.app_context()` i przekazujemy dalej same id.
Nie trzymamy otwartego kontekstu aplikacji na czas testu: Flask-Login zapamiętuje
`current_user` w `g`, więc wspólny kontekst mieszałby zalogowane konta między żądaniami.
"""
import itertools
from datetime import date, time

import pytest

from wlogio_app import create_app, db
from wlogio_app.models import MonthConfig, User, WorkEntry

PASSWORD = 'haslo-testowe-1'
_seq = itertools.count(1)


@pytest.fixture(autouse=True)
def szybkie_hasla(monkeypatch):
    """Hashowanie haseł z 1000 iteracji zamiast ~600 tys. — testy są wtedy kilkadziesiąt razy szybsze."""
    from werkzeug.security import generate_password_hash as _gen
    from wlogio_app import models
    monkeypatch.setattr(models, 'generate_password_hash',
                        lambda pw, method='pbkdf2:sha256', **kw: _gen(pw, method='pbkdf2:sha256:1000'))


@pytest.fixture
def app():
    app = create_app('testing')
    with app.app_context():
        db.create_all()
    yield app
    with app.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture
def make_user(app):
    """Fabryka kont: make_user('company'|'individual'|'employee', company=<id firmy>) -> id."""
    def _make(account_type, name=None, company=None, pin=None, **extra):
        n = next(_seq)
        with app.app_context():
            u = User(account_type=account_type, name=name or f'{account_type}-{n}',
                     company_id=company, is_active=True, pin=pin, **extra)
            if account_type == 'employee':
                u.login = f'prac{n}'
            else:
                u.email = f'{account_type}{n}@test.pl'
            u.set_password(PASSWORD)
            db.session.add(u)
            db.session.commit()
            return u.id
    return _make


@pytest.fixture
def identifier(app):
    """Zwraca login/e-mail konta o danym id."""
    def _get(user_id):
        with app.app_context():
            u = db.session.get(User, user_id)
            return u.email or u.login
    return _get


@pytest.fixture
def login(app, identifier):
    """login(user_id) -> klient testowy zalogowany jako to konto (osobny klient na konto)."""
    def _login(user_id):
        c = app.test_client()
        r = c.post('/login/', data={'identifier': identifier(user_id), 'password': PASSWORD})
        assert r.status_code == 302, 'logowanie testowe nie powiodło się'
        return c
    return _login


@pytest.fixture
def add_entry(app):
    """add_entry(user_id, date, 'work', '08:00', '16:30', hours_billed=8) -> id wpisu."""
    def _add(user_id, day, entry_type='work', start=None, end=None, hours_billed=8, **kw):
        with app.app_context():
            by, bm = (day.year, day.month)
            e = WorkEntry(user_id=user_id, date=day, billing_year=by, billing_month=bm,
                          entry_type=entry_type, hours_billed=hours_billed,
                          hours_worked=hours_billed, **kw)
            if start:
                e.time_start = time.fromisoformat(start)
            if end:
                e.time_end = time.fromisoformat(end)
            db.session.add(e)
            db.session.commit()
            return e.id
    return _add


@pytest.fixture
def month_config(app):
    """month_config(user_id, year, month, hourly_rate=100, **kw) -> id (okres od 1. dnia miesiąca)."""
    def _cfg(user_id, year, month, hourly_rate=100, **kw):
        kw.setdefault('billing_start_day', 1)
        with app.app_context():
            c = MonthConfig(user_id=user_id, billing_year=year, billing_month=month,
                            hourly_rate=hourly_rate, **kw)
            db.session.add(c)
            db.session.commit()
            return c.id
    return _cfg
