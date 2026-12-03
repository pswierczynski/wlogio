"""
periods.py - okresy rozliczeniowe.

Ustawia się tylko PIERWSZY dzień okresu (S). Dzień końcowy jest wyliczany: okres kończy się
dzień przed S-tym dniem kolejnego miesiąca (dla S = 1 to ostatni dzień miesiąca).
Okres zaczynający się S-tego dnia miesiąca X trwa do (S-1)-go dnia miesiąca X+1.

Nazwa okresu = miesiąc, na który przypada więcej dni okresu (liczonych włącznie z datą
rozpoczęcia i zakończenia, wg rzeczywistej długości miesięcy i lat przestępnych). Przy remisie
okres dostaje nazwę miesiąca, w którym się rozpoczął.

Okresy nigdy nie nachodzą na siebie: jeśli okres zaczynający się później (np. po zmianie
okresu rozliczeniowego) zaczyna się przed końcem poprzedniego, poprzedni zostaje skrócony.
Luki między okresami są dozwolone.
"""

import calendar
from datetime import timedelta, date

DEFAULT_START_DAY = 1     # bez żadnej konfiguracji: od 1. do końca miesiąca
MAX_START_DAY = 28        # dni 29-31 nie istnieją w każdym miesiącu — nie dopuszczamy ich jako początku


def _dim(y, m):
    return calendar.monthrange(y, m)[1]


def shift(y, m, k):
    """(rok, miesiąc) przesunięty o k miesięcy."""
    idx = y * 12 + (m - 1) + k
    return idx // 12, idx % 12 + 1


def start_in(y, m, start_day):
    """Data rozpoczęcia okresu zaczynającego się w miesiącu (y, m)."""
    return date(y, m, min(start_day, _dim(y, m)))


def natural_end(y, m, start_day):
    """Koniec okresu zaczynającego się w (y, m): dzień przed początkiem kolejnego okresu."""
    ny, nm = shift(y, m, 1)
    return start_in(ny, nm, start_day) - timedelta(days=1)


def name_of(y, m, start_day):
    """Nazwa (rok, miesiąc) okresu zaczynającego się w (y, m) — miesiąc z większą liczbą dni."""
    s = start_in(y, m, start_day)
    e = natural_end(y, m, start_day)
    n1 = _dim(y, m) - s.day + 1          # dni w miesiącu rozpoczęcia (włącznie z datą rozpoczęcia)
    n2 = (e - s).days + 1 - n1           # dni w miesiącu zakończenia (włącznie z datą zakończenia)
    return (y, m) if n1 >= n2 else shift(y, m, 1)


def nominal_range(y, m, start_day):
    """Zakres dat okresu o nazwie (y, m) przy pierwszym dniu `start_day` (bez skracania)."""
    candidates = [k for k in (shift(y, m, -1), (y, m)) if name_of(k[0], k[1], start_day) == (y, m)]
    # Jednoznacznie: jeden kandydat. Przy niejednoznaczności (zdarza się tylko dla dnia 16 wokół lutego,
    # gdzie dwa okresy dostałyby tę samą nazwę albo żaden) bierzemy okres zaczynający się w miesiącu (y, m).
    sy, sm = candidates[0] if len(candidates) == 1 else (y, m)
    return start_in(sy, sm, start_day), natural_end(sy, sm, start_day)


class PeriodResolver:
    """
    Wyznacza okresy rozliczeniowe konta na podstawie pierwszych dni zapisanych w ustawieniach miesięcy.
    starts: {(rok, miesiąc): pierwszy_dzień}. Miesiąc bez ustawień dziedziczy pierwszy dzień z ostatniego
    wcześniejszego miesiąca z ustawieniami, a gdy takiego nie ma — DEFAULT_START_DAY.
    """

    def __init__(self, starts=None, overrides=None, default=DEFAULT_START_DAY):
        self.starts = dict(starts or {})
        if overrides:
            self.starts.update(overrides)
        self.keys = sorted(self.starts)
        self.default = default

    def start_day(self, y, m):
        s = self.starts.get((y, m))
        if s is not None:
            return s
        earlier = [k for k in self.keys if k < (y, m)]
        return self.starts[earlier[-1]] if earlier else self.default

    def nominal(self, y, m):
        return nominal_range(y, m, self.start_day(y, m))

    def range(self, y, m):
        """(od, do) okresu o nazwie (y, m) po skróceniu o następny okres; None gdy okres zniknął."""
        f, t = self.nominal(y, m)
        nf, _ = self.nominal(*shift(y, m, 1))
        if nf <= t:
            t = nf - timedelta(days=1)    # okres zaczynający się później wygrywa — brak nakładania
        return (f, t) if t >= f else None

    def key_for(self, d):
        """Klucz (rok, miesiąc) okresu, do którego należy data. Data w luce trafia do okresu,
        który skończył się najpóźniej przed nią (a gdy takiego brak — do najbliższego następnego)."""
        cands = [shift(d.year, d.month, k) for k in (-2, -1, 0, 1, 2)]
        ranges = {k: self.range(*k) for k in cands}
        for k, r in ranges.items():
            if r and r[0] <= d <= r[1]:
                return k
        before = [(r[1], k) for k, r in ranges.items() if r and r[1] < d]
        if before:
            return max(before)[1]
        after = [(r[0], k) for k, r in ranges.items() if r and r[0] > d]
        return min(after)[1]
