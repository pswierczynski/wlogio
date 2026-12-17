"""Logika liczenia: godziny z przerwami, podsumowanie miesiąca, potrącenia, formaty."""
from datetime import date, time
from types import SimpleNamespace

import pytest

from wlogio_app.calculator import (
    _count_working_days, apply_deductions, calculate_hours, calculate_month_summary,
    format_breaks, format_currency, format_hours, parse_breaks,
)


def t(s):
    return time.fromisoformat(s)


# --- calculate_hours ---------------------------------------------------------

def test_godziny_bez_przerw():
    r = calculate_hours(t('08:00'), t('16:00'))
    assert r['raw_minutes'] == 480
    assert r['hours_worked'] == 8.0
    assert r['hours_billed'] == 8.0
    assert r['extra_break_minutes'] == 0


def test_przerwa_do_limitu_platnej_nie_odejmuje_czasu():
    # 15 min płatnej przerwy (domyślnie) nie zmniejsza czasu pracy
    r = calculate_hours(t('08:00'), t('16:00'), [(t('12:00'), t('12:15'))])
    assert r['break_minutes'] == 15
    assert r['extra_break_minutes'] == 0
    assert r['hours_billed'] == 8.0


def test_nadprogramowa_przerwa_jest_odejmowana():
    # przerwa 30 min, płatne 15 -> odejmujemy 15 min: 8h30 - 15 min = 8h15
    r = calculate_hours(t('08:00'), t('16:30'), [(t('12:00'), t('12:30'))])
    assert r['extra_break_minutes'] == 15
    assert r['hours_worked'] == 8.25
    assert r['hours_billed'] == 8.25


def test_kilka_przerw_sumuje_sie():
    r = calculate_hours(t('08:00'), t('17:00'), [(t('10:00'), t('10:15')), (t('12:00'), t('12:45'))])
    assert r['break_minutes'] == 60
    assert r['extra_break_minutes'] == 45
    assert r['hours_worked'] == 8.25


def test_zmiana_przez_polnoc():
    r = calculate_hours(t('22:00'), t('06:00'))
    assert r['raw_minutes'] == 480
    assert r['hours_billed'] == 8.0


@pytest.mark.parametrize('end, expected', [
    ('16:07', 8.0),    # 8,117 h -> najbliższe 15 min = 8,00
    ('16:08', 8.25),   # 8,133 h -> 8,25
])
def test_zaokraglanie_do_15_minut(end, expected):
    assert calculate_hours(t('08:00'), t(end), round_minutes=15)['hours_billed'] == expected


def test_zaokraglanie_do_minuty_nie_zmienia_wyniku():
    assert calculate_hours(t('08:00'), t('16:07'), round_minutes=1)['hours_billed'] == pytest.approx(8 + 7 / 60)


def test_wlasny_limit_platnej_przerwy():
    r = calculate_hours(t('08:00'), t('16:00'), [(t('12:00'), t('12:30'))], paid_break_minutes=30)
    assert r['extra_break_minutes'] == 0


# --- przerwy: zapis tekstowy ---------------------------------------------------

def test_parse_i_format_przerw_sa_odwrotne():
    raw = '10:00-10:15;12:00-12:30'
    parsed = parse_breaks(raw)
    assert parsed == [(t('10:00'), t('10:15')), (t('12:00'), t('12:30'))]
    assert format_breaks(parsed) == raw


@pytest.mark.parametrize('raw', ['', '   ', None, 'abc', '10:00', '25:00-26:00'])
def test_parse_przerw_ignoruje_smieci(raw):
    assert parse_breaks(raw) == []


def test_format_pustych_przerw_to_none():
    assert format_breaks([]) is None


# --- dni robocze --------------------------------------------------------------

def test_dni_robocze_stycznia_2026():
    assert _count_working_days((date(2026, 1, 1), date(2026, 1, 31)), [0, 1, 2, 3, 4]) == 22


def test_dni_robocze_z_sobota_i_tekstowym_zapisem():
    assert _count_working_days((date(2026, 1, 1), date(2026, 1, 31)), '0,1,2,3,4,5') == 27


# --- calculate_month_summary --------------------------------------------------

MON = date(2026, 1, 5)   # poniedziałek
SAT = date(2026, 1, 10)  # sobota


def entry(day, kind='work', billed=8, start=None, end='x', remote=False):
    return SimpleNamespace(date=day, entry_type=kind, hours_billed=billed, is_remote=remote,
                           time_start=start, time_end=(None if start and end is None else end))


def summary(entries, **kw):
    kw.setdefault('hourly_rate', 100)
    kw.setdefault('expected_hours', 160)
    return calculate_month_summary(entries, **kw)


def test_zwykly_dzien_pracy():
    s = summary([entry(MON)])
    assert s['actual_salary'] == 800
    assert s['total_hours'] == 8
    assert s['overtime_hours'] == 0
    assert s['work_days'] == 1


def test_nadgodziny_ze_stawka_150_procent():
    s = summary([entry(MON, billed=10)], overtime_rate=150)
    assert s['overtime_hours'] == 2
    assert s['actual_salary'] == 8 * 100 + 2 * 100 * 1.5


def test_niedobor_godzin_daje_ujemne_nadgodziny():
    s = summary([entry(MON, billed=6)])
    assert s['overtime_hours'] == -2
    assert s['actual_salary'] == 600


def test_praca_w_dzien_wolny_wg_stawki_offday():
    s = summary([entry(SAT, billed=8)], offday_rate=200)
    assert s['actual_salary'] == 8 * 100 * 2
    assert s['overtime_hours'] == 0    # dzień wolny nie liczy się do nadgodzin


def test_urlop_wypoczynkowy_jest_platny():
    s = summary([entry(MON, 'vacation')])
    assert s['actual_salary'] == 800
    assert s['vacation_days'] == 1 and s['work_days'] == 1
    assert s['overtime_hours'] == 0


def test_urlop_na_zadanie_liczy_sie_do_urlopowych():
    s = summary([entry(MON, 'on_demand')])
    assert s['on_demand_days'] == 1 and s['vacation_days'] == 1


def test_urlop_bezplatny_bez_pensji_i_godzin():
    s = summary([entry(MON, 'unpaid', billed=0)])
    assert s['actual_salary'] == 0
    assert s['total_hours'] == 0
    assert s['unpaid_days'] == 1


def test_chorobowe_ze_stawka_80_procent():
    s = summary([entry(MON, 'sick_leave')], sick_pay_rate=80)
    assert s['actual_salary'] == pytest.approx(640)
    assert s['sick_adjustment'] == pytest.approx(-160)
    assert s['sick_days'] == 1


@pytest.mark.parametrize('kind, field', [
    ('holiday', 'holiday_days'), ('care_leave', 'care_leave_days'),
    ('force_majeure', 'force_majeure_days'), ('child_care', 'child_care_days'),
])
def test_pozostale_rodzaje_dni_sa_platne_i_liczone(kind, field):
    s = summary([entry(MON, kind)])
    assert s['actual_salary'] == 800
    assert s[field] == 1


def test_praca_zdalna_jest_liczona_osobno():
    s = summary([entry(MON, remote=True)])
    assert s['remote_days'] == 1
    assert s['actual_salary'] == 800


def test_dzien_pracy_bez_zakonczenia_jest_pomijany():
    s = summary([entry(MON, start=time(8, 0), end=None)])
    assert s['total_hours'] == 0
    assert s['actual_salary'] == 0
    assert s['work_days'] == 0


def test_premia_dodaje_sie_do_wyplaty():
    s = summary([entry(MON)], bonus=250)
    assert s['bonus'] == 250
    assert s['total_with_bonus'] == 1050


def test_niestandardowe_godziny_dobowe():
    s = summary([entry(MON, billed=7)], hours_per_day=7)
    assert s['overtime_hours'] == 0
    assert s['actual_salary'] == 700


def test_pusty_miesiac():
    s = summary([])
    assert s['total_hours'] == 0 and s['actual_salary'] == 0 and s['work_days'] == 0


# --- apply_deductions ---------------------------------------------------------

def test_potracenia_przyklad_z_dokumentacji():
    # 1000 - 10 = 990; 15% z 990 = 148,50; 990 - 148,50 - 20 = 821,50
    r = apply_deductions(1000, [
        {'name': 'a', 'kind': 'fixed', 'value': 10},
        {'name': 'b', 'kind': 'percent', 'value': 15},
        {'name': 'c', 'kind': 'fixed', 'value': 20},
    ])
    assert [s['amount'] for s in r['steps']] == [10, 148.5, 20]
    assert r['net'] == 821.5
    assert r['total'] == 178.5


def test_potracenie_nie_przekracza_pozostalej_kwoty():
    r = apply_deductions(100, [{'name': 'x', 'kind': 'fixed', 'value': 150}])
    assert r['net'] == 0
    assert r['steps'][0]['amount'] == 100


def test_potracenia_bez_listy_nie_zmieniaja_kwoty():
    assert apply_deductions(500, [])['net'] == 500
    assert apply_deductions(500, None)['net'] == 500


def test_potracenie_od_zerowej_kwoty():
    r = apply_deductions(0, [{'name': 'x', 'kind': 'percent', 'value': 20}])
    assert r['net'] == 0 and r['total'] == 0


def test_potracenia_obiekty_i_slowniki_sa_rownowazne():
    obj = SimpleNamespace(name='x', kind='percent', value=10)
    assert apply_deductions(200, [obj])['net'] == apply_deductions(200, [{'name': 'x', 'kind': 'percent', 'value': 10}])['net'] == 180


# --- formaty -----------------------------------------------------------------

def test_format_godzin():
    assert format_hours(8.25) == '8h 15min'
    assert format_hours(0) == '0h 00min'


def test_format_kwoty():
    assert format_currency(12655.5) == '12\u00a0655,50 zł'
    assert format_currency('nie liczba') == '0,00 zł'
