"""Terminal (kiosk): przyjście, przerwa, wyjście oraz ochrona PIN-em."""
import pytest

from wlogio_app import db
from wlogio_app.models import WorkEntry


@pytest.fixture
def terminal(app, make_user):
    """Terminal firmy z jednym pracownikiem (PIN 1234); klient ma sesję właściciela terminala."""
    firma = make_user('company')
    prac = make_user('employee', company=firma, pin='1234')
    c = app.test_client()
    with c.session_transaction() as s:
        s['terminal_owner_id'] = firma
    return c, firma, prac


def clock(c, prac, action, pin='1234'):
    return c.post('/terminal/clock', json={'user_id': prac, 'action': action, 'pin': pin})


def entry_of(app, prac):
    with app.app_context():
        return WorkEntry.query.filter_by(user_id=prac, entry_type='work').first()


def test_pelny_cykl_przyjscie_przerwa_wyjscie(app, terminal):
    c, _, prac = terminal
    assert clock(c, prac, 'clock_in').status_code == 200
    e = entry_of(app, prac)
    assert e.time_start is not None and e.time_end is None
    assert clock(c, prac, 'break_start').status_code == 200
    assert clock(c, prac, 'break_end').status_code == 200
    assert clock(c, prac, 'clock_out').status_code == 200
    e = entry_of(app, prac)
    assert e.time_end is not None and float(e.hours_billed) >= 0


def test_nie_mozna_zarejestrowac_przyjscia_dwa_razy(terminal):
    c, _, prac = terminal
    assert clock(c, prac, 'clock_in').status_code == 200
    assert clock(c, prac, 'clock_in').status_code == 400


def test_wyjscie_bez_przyjscia_jest_odrzucone(app, terminal):
    c, _, prac = terminal
    assert clock(c, prac, 'clock_out').status_code == 400
    assert entry_of(app, prac) is None


def test_zly_pin_nie_tworzy_wpisu(app, terminal):
    c, _, prac = terminal
    assert clock(c, prac, 'clock_in', pin='0000').status_code == 401
    assert entry_of(app, prac) is None


def test_terminal_nie_dziala_bez_sesji_wlasciciela(app, make_user):
    prac = make_user('employee', company=make_user('company'), pin='1234')
    assert clock(app.test_client(), prac, 'clock_in').status_code == 401


def test_terminal_firmy_nie_rejestruje_cudzego_pracownika(app, terminal, make_user):
    c, _, _ = terminal
    cudzy = make_user('employee', company=make_user('company'), pin='1234')
    assert clock(c, cudzy, 'clock_in').status_code == 401
    assert entry_of(app, cudzy) is None


def test_terminal_konta_indywidualnego_nie_wymaga_pinu(app, make_user):
    uid = make_user('individual')
    c = app.test_client()
    with c.session_transaction() as s:
        s['terminal_owner_id'] = uid
    assert clock(c, uid, 'clock_in', pin='').status_code == 200
