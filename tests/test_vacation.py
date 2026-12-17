"""Pula urlopowa: wymiar, wykorzystanie, przeniesienie zaległego urlopu i jego wygaśnięcie."""
from datetime import date

import pytest

from wlogio_app import calculator, db
from wlogio_app.calculator import (
    calculate_vacation_used, effective_carry, get_next_vacation_number,
    get_or_create_vacation_balance, vacation_pool,
)


class FakeDate(date):
    _today = date(2026, 6, 1)

    @classmethod
    def today(cls):
        return cls._today


@pytest.fixture
def today(monkeypatch):
    """today(2026, 6, 1) ustawia „dzisiaj” w module calculator."""
    def _set(y, m, d):
        FakeDate._today = date(y, m, d)
        monkeypatch.setattr(calculator, 'date', FakeDate)
    return _set


def test_nowa_pula_ma_domyslny_wymiar(app, make_user, today):
    today(2026, 6, 1)
    uid = make_user('individual')
    with app.app_context():
        p = vacation_pool(uid, 2026, db.session)
        assert (p['total'], p['used'], p['remaining']) == (26, 0, 26)


def test_wykorzystane_dni_zmniejszaja_pule(app, make_user, add_entry, today):
    today(2026, 6, 1)
    uid = make_user('individual')
    add_entry(uid, date(2026, 3, 2), 'vacation')
    add_entry(uid, date(2026, 3, 3), 'vacation')
    add_entry(uid, date(2026, 3, 4), 'on_demand')     # na żądanie też zmniejsza pulę
    with app.app_context():
        p = vacation_pool(uid, 2026, db.session)
        assert p['used'] == 3 and p['remaining'] == 23
        used = calculate_vacation_used(uid, 2026, db.session)
        assert used['used_vacation'] == 3 and used['used_on_demand'] == 1


def test_inne_rodzaje_nieobecnosci_nie_zmniejszaja_puli_wypoczynkowej(app, make_user, add_entry, today):
    today(2026, 6, 1)
    uid = make_user('individual')
    add_entry(uid, date(2026, 3, 2), 'care_leave')
    add_entry(uid, date(2026, 3, 3), 'sick_leave')
    with app.app_context():
        assert vacation_pool(uid, 2026, db.session)['used'] == 0
        assert calculate_vacation_used(uid, 2026, db.session)['used_care_leave'] == 1


def test_numer_kolejnego_dnia_urlopu(app, make_user, add_entry):
    uid = make_user('individual')
    add_entry(uid, date(2026, 3, 2), 'vacation')
    with app.app_context():
        assert get_next_vacation_number(uid, 2026, db.session) == 2


def test_niewykorzystany_urlop_przechodzi_na_kolejny_rok(app, make_user, add_entry, today):
    today(2026, 2, 1)
    uid = make_user('individual')
    with app.app_context():
        get_or_create_vacation_balance(uid, db.session, 2025)
    for d in range(1, 7):                              # 6 dni urlopu w 2025
        add_entry(uid, date(2025, 3, d), 'vacation')
    with app.app_context():
        p = vacation_pool(uid, 2026, db.session)
        assert p['balance'].carry_over == 20          # 26 - 6
        assert p['total'] == 46                       # 26 + 20, przed 30 września obowiązuje w całości


def test_przeniesienie_wygasa_po_30_wrzesnia(app, make_user, add_entry, today):
    today(2026, 2, 1)
    uid = make_user('individual')
    with app.app_context():
        get_or_create_vacation_balance(uid, db.session, 2025)
    add_entry(uid, date(2025, 3, 3), 'vacation')       # 25 dni zaległych
    with app.app_context():
        get_or_create_vacation_balance(uid, db.session, 2026)
    add_entry(uid, date(2026, 5, 4), 'vacation')       # 1 dzień wzięty z puli przed 30.09

    today(2026, 10, 15)
    with app.app_context():
        p = vacation_pool(uid, 2026, db.session)
        assert p['carry'] == 1                         # zostaje tylko część wykorzystana do 30.09
        assert p['carry_expired'] == 24
        assert p['total'] == 26 + 1


def test_effective_carry_brak_przeniesienia(app, make_user, today):
    today(2026, 11, 1)
    uid = make_user('individual')
    with app.app_context():
        b = get_or_create_vacation_balance(uid, db.session, 2026)
        assert effective_carry(b, db.session) == 0
