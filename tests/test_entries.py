"""Wpisy czasu pracy: dodawanie, edycja, walidacja, kosz, zakresy urlopów."""
from datetime import date

import pytest

from wlogio_app import db
from wlogio_app.models import TrashEntry, WorkEntry

ADD = '/entries/add'


@pytest.fixture
def konto(make_user, month_config):
    uid = make_user('individual')
    month_config(uid, 2026, 1, hourly_rate=100)
    return uid


def work(app, uid, day):
    with app.app_context():
        return WorkEntry.query.filter_by(user_id=uid, date=day, entry_type='work').first()


def test_dodanie_dnia_pracy_liczy_godziny(app, konto, login):
    r = login(konto).post(ADD, data={'date': '2026-01-05', 'entry_type': 'work',
                                     'time_start': '08:00', 'time_end': '16:30',
                                     'break_start_0': '12:00', 'break_end_0': '12:30'})
    assert r.status_code == 302
    e = work(app, konto, date(2026, 1, 5))
    assert float(e.hours_worked) == 8.25 and float(e.hours_billed) == 8.25    # 30 min przerwy, 15 płatne
    assert (e.billing_year, e.billing_month) == (2026, 1)


def test_pierwszy_wpis_miesiaca_dopisuje_swieta(app, konto, login):
    login(konto).post(ADD, data={'date': '2026-01-05', 'entry_type': 'work',
                                 'time_start': '08:00', 'time_end': '16:00'})
    with app.app_context():
        swieta = WorkEntry.query.filter_by(user_id=konto, entry_type='holiday').all()
        assert {e.date for e in swieta} >= {date(2026, 1, 1), date(2026, 1, 6)}


def test_duplikat_daty_jest_odrzucony(app, konto, add_entry, login):
    add_entry(konto, date(2026, 1, 5), start='08:00', end='16:00')
    c = login(konto)
    c.post(ADD, data={'date': '2026-01-05', 'entry_type': 'work', 'time_start': '09:00', 'time_end': '17:00'})
    assert work(app, konto, date(2026, 1, 5)).time_start.hour == 8
    with c.session_transaction() as s:
        assert any('już istnieje' in m for _, m in s['_flashes'])


@pytest.mark.parametrize('start, end, fragment', [
    ('', '16:00', 'przyjścia jest wymagana'),
    ('08:00', '08:00', 'różna od godziny przyjścia'),
])
def test_walidacja_godzin_po_stronie_serwera(app, konto, login, start, end, fragment):
    c = login(konto)
    c.post(ADD, data={'date': '2026-01-05', 'entry_type': 'work', 'time_start': start, 'time_end': end})
    assert work(app, konto, date(2026, 1, 5)) is None
    with c.session_transaction() as s:
        assert any(fragment in m for _, m in s['_flashes'])


def test_edycja_przelicza_godziny(app, konto, add_entry, login):
    eid = add_entry(konto, date(2026, 1, 5), start='08:00', end='16:00')
    login(konto).post(f'/entries/edit/{eid}', data={'date': '2026-01-05', 'entry_type': 'work',
                                                    'time_start': '07:00', 'time_end': '17:00'})
    e = work(app, konto, date(2026, 1, 5))
    assert e.time_start.hour == 7 and float(e.hours_billed) == 10.0


def test_usuniety_dzien_trafia_do_kosza_i_mozna_go_przywrocic(app, konto, add_entry, login):
    eid = add_entry(konto, date(2026, 1, 5), start='08:00', end='16:00')
    c = login(konto)
    c.post(f'/entries/delete/{eid}')
    with app.app_context():
        assert db.session.get(WorkEntry, eid) is None
        kosz = TrashEntry.query.filter_by(user_id=konto).one()
        kid = kosz.id
        assert kosz.time_start.hour == 8
    c.post('/app/trash/restore', data={'entry_ids': [kid]})
    e = work(app, konto, date(2026, 1, 5))
    assert e is not None and e.time_end.hour == 16
    with app.app_context():
        assert TrashEntry.query.filter_by(user_id=konto).count() == 0


def test_przywrocenie_pomija_dzien_ktory_ma_juz_nowy_wpis(app, konto, add_entry, login):
    eid = add_entry(konto, date(2026, 1, 5), start='08:00', end='16:00')
    c = login(konto)
    c.post(f'/entries/delete/{eid}')
    add_entry(konto, date(2026, 1, 5), start='10:00', end='18:00')
    with app.app_context():
        kid = TrashEntry.query.filter_by(user_id=konto).one().id
    c.post('/app/trash/restore', data={'entry_ids': [kid]})
    assert work(app, konto, date(2026, 1, 5)).time_start.hour == 10     # nowy wpis nietknięty
    with app.app_context():
        assert TrashEntry.query.filter_by(user_id=konto).count() == 1   # stary nadal w koszu


def test_zakres_urlopu_pomija_weekendy_i_swieta(app, konto, login):
    # 2–9.01.2026: pon–pt 2,5,6(święto),7,8,9 + sob/nie 3,4 -> urlop tylko w dni robocze, bez święta
    login(konto).post('/entries/add-range', data={'date_from': '2026-01-02', 'date_to': '2026-01-09',
                                                  'range_type': 'vacation'})
    with app.app_context():
        dni = {e.date.day for e in WorkEntry.query.filter_by(user_id=konto, entry_type='vacation')}
    assert dni == {2, 5, 7, 8, 9}


def test_urlop_zmniejsza_pule_urlopowa(app, konto, login):
    from wlogio_app.calculator import vacation_pool
    login(konto).post('/entries/add-range', data={'date_from': '2026-01-12', 'date_to': '2026-01-14',
                                                  'range_type': 'vacation'})
    with app.app_context():
        assert vacation_pool(konto, 2026, db.session)['used'] == 3
