"""Uprawnienia: kto widzi i zmienia czyje dane (izolacja firm, ograniczenia pracownika, PIN, eksport)."""
import re
from datetime import date

import pytest

from wlogio_app import db
from wlogio_app.models import MonthConfig, User, WorkEntry

# Endpointy dostępne bez logowania (reszta ma odsyłać do logowania albo zwracać 401/403)
PUBLIC = {'auth.login', 'auth.register', 'auth.register_legacy', 'static',
          'landing_assets', 'landing_index', 'landing_polityka_prywatnosci', 'landing_regulamin',
          'welcome.verify_password'}


def _sample_path(rule):
    p = re.sub(r'<int:\w+>', '1', rule)
    return re.sub(r'<(?:\w+:)?\w+>', 'x', p)


def _all_endpoints(app):
    out = []
    for r in app.url_map.iter_rules():
        if r.endpoint in PUBLIC:
            continue
        for m in sorted(r.methods - {'HEAD', 'OPTIONS'}):
            out.append((r.endpoint, m, _sample_path(r.rule)))
    return sorted(out)


def test_kazdy_endpoint_poza_publicznymi_wymaga_logowania(app):
    c = app.test_client()
    nieoslonione = []
    for endpoint, method, path in _all_endpoints(app):
        r = c.open(path, method=method, json={} if method == 'POST' and path.startswith('/terminal') else None)
        zablokowane = r.status_code in (401, 403) or (r.status_code == 302 and '/login' in r.headers.get('Location', ''))
        if not zablokowane:
            nieoslonione.append((endpoint, method, r.status_code))
    assert not nieoslonione, f'Endpointy dostępne bez logowania: {nieoslonione}'


def test_logowanie_bledne_haslo_nie_loguje(app, make_user, identifier):
    uid = make_user('individual')
    c = app.test_client()
    r = c.post('/login/', data={'identifier': identifier(uid), 'password': 'zle'})
    assert r.status_code == 200
    assert c.get('/app/').status_code == 302


def test_nieaktywne_konto_nie_moze_sie_zalogowac(app, make_user, identifier):
    uid = make_user('individual')
    with app.app_context():
        db.session.get(User, uid).is_active = False
        db.session.commit()
    r = app.test_client().post('/login/', data={'identifier': identifier(uid), 'password': 'haslo-testowe-1'})
    assert r.status_code == 200


# --- Izolacja między firmami ---------------------------------------------------

@pytest.fixture
def two_companies(make_user):
    a = make_user('company', name='Firma A')
    b = make_user('company', name='Firma B')
    return dict(a=a, b=b,
                a_emp=make_user('employee', name='Anna', company=a),
                b_emp=make_user('employee', name='Bartek', company=b))


def test_firma_nie_wybierze_cudzego_pracownika(login, two_companies):
    c = login(two_companies['a'])
    r = c.post(f"/app/employees/{two_companies['b_emp']}/select")
    assert r.status_code in (403, 404)
    with c.session_transaction() as s:
        assert s.get('viewing_employee_id') != two_companies['b_emp']


@pytest.mark.parametrize('suffix', ['profile', 'settings'])
def test_firma_nie_zobaczy_profilu_ani_ustawien_cudzego_pracownika(login, two_companies, suffix):
    c = login(two_companies['a'])
    assert c.get(f"/app/employees/{two_companies['b_emp']}/{suffix}").status_code in (403, 404)


def test_firma_nie_usunie_cudzego_pracownika(app, login, two_companies):
    c = login(two_companies['a'])
    r = c.post(f"/app/employees/{two_companies['b_emp']}/delete", data={'pin': '0000'})
    assert r.status_code in (302, 403, 404)
    with app.app_context():
        assert db.session.get(User, two_companies['b_emp']) is not None


def test_podstawiony_w_sesji_cudzy_pracownik_jest_odrzucany(app, two_companies, login):
    """Druga linia obrony: nawet gdy w sesji znajdzie się id cudzego pracownika, dane nie powstają."""
    c = login(two_companies['a'])
    with c.session_transaction() as s:
        s['viewing_employee_id'] = two_companies['b_emp']
    c.post('/entries/add', data={'date': '2026-01-05', 'entry_type': 'work',
                                 'time_start': '08:00', 'time_end': '16:00'})
    with app.app_context():
        assert WorkEntry.query.filter_by(user_id=two_companies['b_emp']).count() == 0
    with c.session_transaction() as s:
        assert s.get('viewing_employee_id') != two_companies['b_emp']


def test_firma_edytuje_wpis_wlasnego_pracownika(app, two_companies, add_entry, login):
    """Kontrola dla testów negatywnych poniżej: ta sama operacja na swoim pracowniku działa."""
    eid = add_entry(two_companies['a_emp'], date(2026, 1, 5), start='08:00', end='16:00')
    c = login(two_companies['a'])
    c.post(f"/app/employees/{two_companies['a_emp']}/select")
    c.post(f'/entries/edit/{eid}', data={'date': '2026-01-05', 'entry_type': 'work',
                                         'time_start': '07:00', 'time_end': '15:00'})
    with app.app_context():
        assert db.session.get(WorkEntry, eid).time_start.hour == 7


def test_pracownik_w_trybie_pelnym_dodaje_wpisy_w_panelu(app, make_user, login):
    """Kontrola dla testu trybu „terminal”: po zmianie trybu firmy to samo żądanie działa."""
    firma = make_user('company', employee_entry_mode='full')
    prac = make_user('employee', company=firma)
    login(prac).post('/entries/add', data={'date': '2026-01-05', 'entry_type': 'work',
                                           'time_start': '08:00', 'time_end': '16:00'})
    with app.app_context():
        # poza wpisem pracy aplikacja sama dopisuje święta miesiąca, więc liczymy tylko pracę
        assert WorkEntry.query.filter_by(user_id=prac, entry_type='work').count() == 1


def test_firma_widzi_wlasnego_pracownika(login, two_companies):
    c = login(two_companies['a'])
    assert c.get(f"/app/employees/{two_companies['a_emp']}/profile").status_code == 200
    assert c.post(f"/app/employees/{two_companies['a_emp']}/select").status_code in (200, 302)


def test_pracownik_nie_ma_dostepu_do_funkcji_firmowych(login, two_companies):
    c = login(two_companies['a_emp'])
    assert c.get('/app/employees/new').status_code == 403
    assert c.post(f"/app/employees/{two_companies['a_emp']}/delete").status_code == 403
    assert c.get(f"/app/employees/{two_companies['a_emp']}/settings").status_code == 403


# --- Wpisy: dostęp do cudzych dni ----------------------------------------------

def test_konto_indywidualne_nie_edytuje_ani_nie_usuwa_cudzego_wpisu(app, make_user, add_entry, login):
    a, b = make_user('individual'), make_user('individual')
    eid = add_entry(b, date(2026, 1, 5), start='08:00', end='16:00')
    c = login(a)
    assert c.get(f'/entries/edit/{eid}').status_code in (403, 404)
    c.post(f'/entries/edit/{eid}', data={'date': '2026-01-05', 'entry_type': 'work',
                                         'time_start': '07:00', 'time_end': '19:00'})
    c.post(f'/entries/delete/{eid}')
    with app.app_context():
        e = db.session.get(WorkEntry, eid)
        assert e is not None and e.time_start.hour == 8 and e.time_end.hour == 16


def test_firma_nie_zmieni_wpisu_pracownika_innej_firmy(app, two_companies, add_entry, login):
    eid = add_entry(two_companies['b_emp'], date(2026, 1, 5), start='08:00', end='16:00')
    c = login(two_companies['a'])
    c.post(f"/app/employees/{two_companies['a_emp']}/select")
    c.post(f'/entries/edit/{eid}', data={'date': '2026-01-05', 'entry_type': 'work',
                                         'time_start': '07:00', 'time_end': '19:00'})
    c.post(f'/entries/delete/{eid}')
    with app.app_context():
        e = db.session.get(WorkEntry, eid)
        assert e is not None and e.time_start.hour == 8


def test_pracownik_w_trybie_terminal_nie_dodaje_wpisow_w_panelu(app, two_companies, login):
    c = login(two_companies['a_emp'])           # domyślnie firma pozwala tylko na terminal
    c.post('/entries/add', data={'date': '2026-01-05', 'entry_type': 'work',
                                 'time_start': '08:00', 'time_end': '16:00'})
    with app.app_context():
        assert WorkEntry.query.filter_by(user_id=two_companies['a_emp'], entry_type='work').count() == 0


def test_pracownik_nie_zmienia_ustawien_miesiaca(app, two_companies, month_config, login):
    month_config(two_companies['a_emp'], 2026, 1, hourly_rate=100)
    c = login(two_companies['a_emp'])
    c.post('/settings/month/2026/1', data={'hourly_rate': '999', 'billing_start_day': '1'})
    with app.app_context():
        cfg = MonthConfig.query.filter_by(user_id=two_companies['a_emp']).one()
        assert float(cfg.hourly_rate) == 100


# --- PIN ---------------------------------------------------------------------

def pin_of(app, uid):
    with app.app_context():
        return db.session.get(User, uid).pin


def test_konto_indywidualne_losuje_wlasny_pin(app, make_user, login):
    uid = make_user('individual', pin='1000')
    login(uid).post('/settings/profile', data={'action': 'regenerate_pin'})
    new = pin_of(app, uid)
    assert new != '1000' and re.fullmatch(r'[1-9]\d{3}', new)


def test_firma_losuje_pin_swojemu_pracownikowi(app, make_user, login):
    firma = make_user('company')
    prac = make_user('employee', company=firma, pin='1000')
    login(firma).post(f'/app/employees/{prac}/profile', data={'action': 'regenerate_pin'})
    assert pin_of(app, prac) != '1000'


def test_firma_nie_zmienia_wlasnego_pinu(app, make_user, login):
    firma = make_user('company', pin='1000')
    login(firma).post('/settings/profile', data={'action': 'regenerate_pin'})
    assert pin_of(app, firma) == '1000'


def test_pracownik_nie_zmienia_wlasnego_pinu(app, make_user, login):
    firma = make_user('company')
    prac = make_user('employee', company=firma, pin='1000')
    login(prac).post('/settings/profile', data={'action': 'regenerate_pin'})
    assert pin_of(app, prac) == '1000'


def test_firma_nie_zmienia_pinu_cudzego_pracownika(app, two_companies, make_user, login):
    with app.app_context():
        db.session.get(User, two_companies['b_emp']).pin = '1000'
        db.session.commit()
    r = login(two_companies['a']).post(f"/app/employees/{two_companies['b_emp']}/profile",
                                       data={'action': 'regenerate_pin'})
    assert r.status_code in (403, 404)
    assert pin_of(app, two_companies['b_emp']) == '1000'


def test_moje_konto_dziala_dla_kazdego_typu_konta(make_user, login):
    firma = make_user('company')
    for uid in (make_user('individual'), firma, make_user('employee', company=firma)):
        assert login(uid).get('/settings/profile').status_code == 200


# --- Eksport -----------------------------------------------------------------

def test_eksport_csv_zawiera_tylko_wlasne_dane(make_user, add_entry, month_config, login):
    a, b = make_user('individual'), make_user('individual')
    month_config(a, 2026, 1)
    month_config(b, 2026, 1)
    add_entry(a, date(2026, 1, 5), start='08:00', end='16:00', notes='moja-notatka')
    add_entry(b, date(2026, 1, 6), start='08:00', end='16:00', notes='cudza-notatka')
    r = login(a).post('/app/export/', data={'format': 'csv'})
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert '2026-01-05' in body              # kontrola: eksport w ogóle zawiera dane konta
    assert '2026-01-06;Praca' not in body    # wpis drugiego konta (6.01 to też święto, więc szukamy typu Praca)


def test_firma_bez_wybranego_pracownika_nie_eksportuje(two_companies, login):
    r = login(two_companies['a']).post('/app/export/', data={'format': 'csv'})
    assert r.status_code in (302, 400, 403)
    assert r.mimetype != 'text/csv'


# --- Terminal ----------------------------------------------------------------

def test_terminal_pin_bez_sesji_terminala_jest_odrzucony(app, make_user):
    prac = make_user('employee', company=make_user('company'), pin='1234')
    r = app.test_client().post('/terminal/verify-pin', json={'user_id': prac, 'pin': '1234'})
    assert r.status_code == 401


def test_terminal_przyjmuje_pin_wlasnego_pracownika_i_odrzuca_zly(app, make_user):
    firma = make_user('company')
    prac = make_user('employee', company=firma, pin='1234')
    c = app.test_client()
    with c.session_transaction() as s:
        s['terminal_owner_id'] = firma
    assert c.post('/terminal/verify-pin', json={'user_id': prac, 'pin': '0000'}).status_code == 401
    assert c.post('/terminal/verify-pin', json={'user_id': prac, 'pin': '1234'}).status_code == 200


def test_terminal_nie_zna_pracownikow_innej_firmy(app, two_companies):
    c = app.test_client()
    with c.session_transaction() as s:
        s['terminal_owner_id'] = two_companies['a']
    r = c.post('/terminal/verify-pin', json={'user_id': two_companies['b_emp'], 'pin': '1234'})
    assert r.status_code == 401
