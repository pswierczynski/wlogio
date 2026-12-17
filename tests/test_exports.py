"""Eksporty CSV / XLSX / PDF: typy plików, zakres dat, ukrywanie kwot, wybór pracownika."""
import io
from datetime import date

import pytest
from openpyxl import load_workbook

from wlogio_app import db
from wlogio_app.models import User


@pytest.fixture
def konto(make_user, month_config, add_entry):
    """Konto indywidualne z wpisami: styczeń (5.01) i luty (10.02) 2026, stawka 100 zł."""
    uid = make_user('individual')
    month_config(uid, 2026, 1)
    month_config(uid, 2026, 2)
    add_entry(uid, date(2026, 1, 5), start='08:00', end='16:00')
    add_entry(uid, date(2026, 2, 10), start='08:00', end='16:00')
    return uid


def export(client, **form):
    form.setdefault('range', 'all')
    return client.post('/app/export/', data=form)


def test_csv_zawiera_wpisy_i_kwoty(login, konto):
    r = export(login(konto), format='csv')
    assert r.status_code == 200
    assert r.mimetype == 'text/csv'
    assert 'attachment' in r.headers['Content-Disposition']
    body = r.get_data(as_text=True)
    assert '2026-01-05;Praca;08:00;16:00' in body
    assert 'Wynagrodzenie;800,00 zł' in body


def test_xlsx_jest_poprawnym_skoroszytem_z_wpisami(login, konto):
    r = export(login(konto), format='xlsx')
    assert r.status_code == 200
    assert r.mimetype == 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    wb = load_workbook(io.BytesIO(r.data))
    tekst = ' '.join(str(c.value) for ws in wb.worksheets for row in ws.iter_rows() for c in row if c.value)
    assert '2026-01-05' in tekst or '05.01.2026' in tekst


def test_pdf_ma_naglowek_pliku_pdf(login, konto):
    r = export(login(konto), format='pdf')
    assert r.status_code == 200
    assert r.mimetype == 'application/pdf'
    assert r.data.startswith(b'%PDF')


def test_nieznany_format_nie_generuje_pliku(login, konto):
    r = export(login(konto), format='docx')
    assert r.status_code == 302


def test_zakres_wlasny_obejmuje_tylko_wybrane_dni(login, konto):
    r = export(login(konto), format='csv', range='custom', date_from='2026-02-01', date_to='2026-02-28')
    body = r.get_data(as_text=True)
    assert '2026-02-10;Praca' in body
    assert '2026-01-05;Praca' not in body


def test_zakres_wlasny_wymaga_obu_dat(login, konto):
    r = export(login(konto), format='csv', range='custom', date_from='2026-02-01')
    assert r.status_code == 302


def test_odwrocony_zakres_dat_jest_odrzucony(login, konto):
    r = export(login(konto), format='csv', range='custom', date_from='2026-03-01', date_to='2026-02-01')
    assert r.status_code == 302


def test_firma_eksportuje_dane_wlasnego_pracownika(make_user, month_config, add_entry, login):
    firma = make_user('company')
    prac = make_user('employee', company=firma)
    month_config(prac, 2026, 1)
    add_entry(prac, date(2026, 1, 5), start='08:00', end='16:00')
    r = export(login(firma), format='csv', employee_id=prac)
    assert r.status_code == 200 and '2026-01-05;Praca' in r.get_data(as_text=True)


def test_firma_nie_eksportuje_pracownika_innej_firmy(make_user, month_config, add_entry, login):
    firma, obca = make_user('company'), make_user('company')
    cudzy = make_user('employee', company=obca)
    month_config(cudzy, 2026, 1)
    add_entry(cudzy, date(2026, 1, 5), start='08:00', end='16:00')
    r = export(login(firma), format='csv', employee_id=cudzy)
    assert r.status_code == 302 and r.mimetype != 'text/csv'


def test_pracownik_eksportuje_tylko_siebie_ignorujac_podane_id(app, make_user, month_config, add_entry, login):
    firma = make_user('company')
    ja, kolega = make_user('employee', company=firma), make_user('employee', company=firma)
    for u in (ja, kolega):
        month_config(u, 2026, 1)
    add_entry(ja, date(2026, 1, 5), start='08:00', end='16:00')
    add_entry(kolega, date(2026, 1, 7), start='08:00', end='16:00')
    body = export(login(ja), format='csv', employee_id=kolega).get_data(as_text=True)
    assert '2026-01-05;Praca' in body
    assert '2026-01-07;Praca' not in body


def test_ukryte_kwoty_nie_trafiaja_do_eksportu_pracownika(app, make_user, month_config, add_entry, login):
    firma = make_user('company', hide_amounts_from_employees=True)
    prac = make_user('employee', company=firma)
    month_config(prac, 2026, 1, hourly_rate=100)
    add_entry(prac, date(2026, 1, 5), start='08:00', end='16:00')
    body = export(login(prac), format='csv').get_data(as_text=True)
    assert '2026-01-05;Praca' in body
    assert 'zł' not in body and 'PLN' not in body and 'Stawka' not in body
