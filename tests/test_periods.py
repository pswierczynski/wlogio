"""Okresy rozliczeniowe: nazwa okresu, zakres dat, dziedziczenie pierwszego dnia."""
from datetime import date

from wlogio_app.periods import PeriodResolver, name_of, nominal_range, shift


def test_shift_przez_granice_roku():
    assert shift(2025, 12, 1) == (2026, 1)
    assert shift(2026, 1, -1) == (2025, 12)
    assert shift(2026, 3, 24) == (2028, 3)


def test_okres_od_1_dnia_to_miesiac_kalendarzowy():
    assert nominal_range(2026, 2, 1) == (date(2026, 2, 1), date(2026, 2, 28))
    assert nominal_range(2028, 2, 1) == (date(2028, 2, 1), date(2028, 2, 29))   # rok przestępny


def test_okres_od_23_dnia_nazywany_wg_miesiaca_z_wieksza_liczba_dni():
    # 23.12.2025 - 22.01.2026: więcej dni w styczniu -> okres „styczeń 2026”
    assert name_of(2025, 12, 23) == (2026, 1)
    assert nominal_range(2026, 1, 23) == (date(2025, 12, 23), date(2026, 1, 22))


def test_resolver_domyslny_pierwszy_dzien_i_dziedziczenie():
    r = PeriodResolver(starts={(2026, 3): 10}, default=1)
    assert r.start_day(2026, 1) == 1          # przed pierwszym ustawieniem: domyślny
    assert r.start_day(2026, 3) == 10         # ustawiony
    assert r.start_day(2026, 6) == 10         # dziedziczony z ostatniego wcześniejszego


def test_resolver_key_for_przypisuje_date_do_okresu():
    r = PeriodResolver(starts={(2026, 1): 23}, default=23)
    assert r.key_for(date(2026, 1, 5)) == (2026, 1)
    assert r.key_for(date(2025, 12, 30)) == (2026, 1)
    assert r.key_for(date(2026, 1, 23)) == (2026, 2)


def test_zakresy_sasiednich_okresow_nie_nachodza_na_siebie():
    r = PeriodResolver(starts={(2026, 1): 1, (2026, 4): 15}, default=1)
    for y, m in [(2026, 1), (2026, 2), (2026, 3), (2026, 4), (2026, 5)]:
        a, b = r.range(y, m)
        na, nb = r.range(*shift(y, m, 1)) or (None, None)
        if na:
            assert b < na
