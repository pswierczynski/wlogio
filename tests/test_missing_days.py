"""Brakujące dni robocze obniżają nadgodziny, a przez nie prognozę (faza 150)."""
from datetime import date

import pytest

from wlogio_app import db
from wlogio_app.routes import dashboard
from wlogio_app.routes.dashboard import build_months_data


@pytest.fixture
def today(monkeypatch):
    def _set(y, m, d):
        monkeypatch.setattr(dashboard, 'local_today', lambda: date(y, m, d))
    return _set


@pytest.fixture
def january(app, make_user, month_config, add_entry):
    """Konto z konfiguracją stycznia 2026 (stawka 100 zł, okres od 1. dnia) i wpisami pon–śr 5–7.01."""
    uid = make_user('individual')
    month_config(uid, 2026, 1, hourly_rate=100)
    return uid


def january_data(app, uid):
    with app.app_context():
        months, _ = build_months_data(uid, None, None, include_empty_current=True, inherit_config=True)
        return next(m for m in months if (m['year'], m['month']) == (2026, 1))


def test_luka_w_dniach_roboczych_obniza_nadgodziny_i_prognoze(app, january, add_entry, today):
    # wpisy: pon 5.01 i wt 6.01 (Trzech Króli = święto, ale wpis jest), śr 7.01; dziś pon 12.01
    for d in (5, 6, 7):
        add_entry(january, date(2026, 1, d))
    today(2026, 1, 12)
    m = january_data(app, january)
    s = m['summary']
    assert s['missing_days'] == 2                       # czw 8.01 i pt 9.01
    assert s['missing_hours'] == 16
    assert s['overtime_hours'] == -16
    # prognoza = wymagane godziny * stawka - braki: (176 - 16) * 100
    assert m['forecast'] == pytest.approx(16000)


def test_dzisiejszy_dzien_nie_jest_brakujacy(app, january, add_entry, today):
    for d in (5, 6, 7):
        add_entry(january, date(2026, 1, d))
    today(2026, 1, 8)
    assert january_data(app, january)['summary']['missing_days'] == 0


def test_dni_przed_pierwszym_wpisem_nie_licza_sie(app, january, add_entry, today):
    add_entry(january, date(2026, 1, 12))
    today(2026, 1, 13)
    assert january_data(app, january)['summary']['missing_days'] == 0


def test_swieto_bez_wpisu_nie_jest_brakujacym_dniem(app, january, add_entry, today):
    add_entry(january, date(2026, 1, 5))
    add_entry(january, date(2026, 1, 7))
    today(2026, 1, 8)                                   # 6.01 to Trzech Króli
    assert january_data(app, january)['summary']['missing_days'] == 0


def test_weekend_nie_jest_brakujacym_dniem(app, january, add_entry, today):
    add_entry(january, date(2026, 1, 9))                # piątek
    add_entry(january, date(2026, 1, 12))               # poniedziałek
    today(2026, 1, 13)
    assert january_data(app, january)['summary']['missing_days'] == 0


def test_urlop_i_zwolnienie_to_wpisy_a_nie_braki(app, january, add_entry, today):
    add_entry(january, date(2026, 1, 5))
    add_entry(january, date(2026, 1, 7), 'vacation')
    add_entry(january, date(2026, 1, 8), 'sick_leave')
    add_entry(january, date(2026, 1, 9), 'unpaid', hours_billed=0)
    today(2026, 1, 12)
    assert january_data(app, january)['summary']['missing_days'] == 0


def test_braki_nie_zmieniaja_wynagrodzenia_z_wpisow(app, january, add_entry, today):
    # kwota „zarobione” liczy się z wpisów i się nie zmienia; spada tylko prognoza
    for d in (5, 7):
        add_entry(january, date(2026, 1, d))
    today(2026, 1, 12)
    m = january_data(app, january)
    assert m['summary']['actual_salary'] == 1600
    assert m['summary']['missing_days'] >= 1
