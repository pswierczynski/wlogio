"""Testy błędów, które już raz wystąpiły na produkcji lub przy rozbudowie."""
from datetime import date

import pytest

from wlogio_app import db
from wlogio_app.routes import analysis, dashboard


def test_moje_konto_dziala_bez_tabeli_terminals(app, make_user, login):
    """Faza 147: brak tabeli `terminals` w bazie (migracja jeszcze niewykonana) nie może dawać błędu 500."""
    firma = make_user('company')
    konta = [make_user('individual'), firma, make_user('employee', company=firma)]
    with app.app_context():
        db.metadata.tables['terminals'].drop(db.engine)
    for uid in konta:
        assert login(uid).get('/settings/profile').status_code == 200


def test_moje_konto_pokazuje_terminale_klienta(app, make_user, login):
    from wlogio_app.models import Terminal
    uid = make_user('individual')
    with app.app_context():
        db.session.add(Terminal(number='WL-0001', owner_id=uid, note='Recepcja'))
        db.session.commit()
    body = login(uid).get('/settings/profile').get_data(as_text=True)
    assert 'WL-0001' in body and 'Recepcja' in body


def test_pin_losowany_zawsze_inny_niz_poprzedni(app, make_user):
    from wlogio_app.models import User
    uid = make_user('individual', pin='1000')
    with app.app_context():
        u = db.session.get(User, uid)
        for _ in range(200):
            stary = u.pin
            assert u.generate_pin() != stary


@pytest.fixture
def ustaw_dzis(monkeypatch):
    def _set(y, m, d):
        monkeypatch.setattr(dashboard, 'local_today', lambda: date(y, m, d))
    return _set


def test_analiza_biezacego_miesiaca_uzywa_prognozy_z_panelu(app, make_user, month_config, add_entry, login, ustaw_dzis):
    """Analiza i panel pokazują dla bieżącego miesiąca tę samą prognozę wynagrodzenia."""
    uid = make_user('individual')
    month_config(uid, 2026, 1, hourly_rate=100)
    for d in (5, 7, 8):
        add_entry(uid, date(2026, 1, d), start='08:00', end='16:00')
    ustaw_dzis(2026, 1, 12)
    with app.app_context():
        months, cur = dashboard.build_months_data(uid, None, None, include_empty_current=True, inherit_config=True)
        m = next(x for x in months if x['is_current'])
        vals = analysis._vals(m)
        assert vals['salary'] == pytest.approx(m['forecast'])
        assert vals['hours'] == pytest.approx(m['summary']['expected_hours'] + m['summary']['overtime_hours'])


def test_panel_i_analiza_renderuja_sie_dla_konta_z_historia(make_user, month_config, add_entry, login):
    uid = make_user('individual')
    for y, mth in ((2024, 3), (2025, 6), (2026, 1)):
        month_config(uid, y, mth)
        add_entry(uid, date(y, mth, 10), start='08:00', end='16:30')
    c = login(uid)
    for path in ('/app/', '/app/analysis/', '/settings/', '/app/trash/', '/app/calendar/', '/entries/add'):
        assert c.get(path).status_code == 200, path
