"""
analysis.py - Analiza: wykresy miesięczne (wynagrodzenie, godziny, nieobecności)
dla całego okresu wprowadzania danych.

Dostępna dla kont 'individual' (własne dane) i 'company' (dane zbiorcze wszystkich
pracowników firmy). Konta 'employee' nie mają dostępu. Liczby pochodzą z tej samej
funkcji build_months_data() co panel pracy i eksport — bez duplikowania logiki.
"""
import calendar as pycal
from datetime import date, timedelta

from flask import Blueprint, render_template, abort, g
from flask_login import login_required, current_user

from wlogio_app.holidays import holidays_for
from wlogio_app.routes.dashboard import build_months_data, get_company_employees

analysis_bp = Blueprint('analysis', __name__)

MONTH_SHORT = {
    1: 'sty', 2: 'lut', 3: 'mar', 4: 'kwi', 5: 'maj', 6: 'cze',
    7: 'lip', 8: 'sie', 9: 'wrz', 10: 'paź', 11: 'lis', 12: 'gru',
}


VACATION_TYPES = ('vacation', 'on_demand')
SICK_TYPES = ('sick_leave',)


def _longest_run(months, types, uid=None):
    """
    Najdłuższa nieprzerwana seria dni nieobecności danego rodzaju. Weekendy i święta
    pomiędzy dniami nieobecności nie przerywają serii (urlop od piątku do poniedziałku
    to jedna seria). Zwraca {'days': liczba dni, 'from': data, 'to': data} lub None.
    """
    dates = sorted({e.date for m in months for e in m['entries'] if e.entry_type in types})
    if not dates:
        return None
    holidays = set()
    for y in {d.year for d in dates} | {d.year + 1 for d in dates}:
        holidays |= set(holidays_for(uid, y))

    def bridged(a, b):
        d = a + timedelta(days=1)
        while d < b:
            if d.weekday() < 5 and d not in holidays:
                return False
            d += timedelta(days=1)
        return True

    best = None
    start = prev = dates[0]
    count = 1
    for d in dates[1:] + [None]:
        if d is not None and bridged(prev, d):
            count += 1
            prev = d
            continue
        if best is None or count > best['days']:
            best = {'days': count, 'from': start, 'to': prev}
        if d is not None:
            start = prev = d
            count = 1
    return best


def _months(uid, **kw):
    """
    build_months_data z pamięcią podręczną na czas jednego żądania: analiza potrzebuje tych
    samych miesięcy kilka razy (sumy, rekordy, narastająco, rok poprzedni) — liczymy raz.
    """
    cache = g.setdefault('_analysis_months', {})
    key = (uid, tuple(sorted(kw.items())))
    if key not in cache:
        cache[key] = build_months_data(uid, **kw)
    return cache[key]


def _vals(m):
    """
    Wartości miesiąca do analizy. Miesiąc zakończony: faktyczne sumy. Bieżący (niepełny):
    prognoza — wymagane godziny + dotychczasowe nadgodziny, wynagrodzenie i potrącenia
    liczone jak prognoza z panelu pracy (z nadgodzinami i premią).
    """
    s = m['summary']
    if m['is_current']:
        return {'salary': m['forecast'], 'deductions': m['forecast_deductions'],
                'hours': s['expected_hours'] + s['overtime_hours']}
    return {'salary': s['net_salary'], 'deductions': s['deductions_total'], 'hours': s['total_hours']}


def _ytd_sum(user_ids, year, upto, field='salary'):
    """
    Suma od 1 stycznia roku `year` do miesiąca bieżącego okresu każdego konta (dla roku
    poprzedniego — do tego samego miesiąca). Bieżący miesiąc wchodzi jako prognoza.
    """
    total = 0.0
    for uid in user_ids:
        months, current_key = _months(uid, date_from=date(year, 1, 1),
                                      include_empty_current=False, inherit_config=True)
        limit = current_key[1] if current_key[0] == upto.year else upto.month
        for m in months:
            if m['year'] != year or m['month'] > limit or not m['entries']:
                continue
            total += _vals(m)[field]
    return total


def _fmt_range(r):
    if not r:
        return None
    a, b = r['from'], r['to']
    if a == b:
        text = a.strftime('%d.%m.%Y')
    elif a.year == b.year:
        text = f"{a.strftime('%d.%m')} – {b.strftime('%d.%m.%Y')}"
    else:
        text = f"{a.strftime('%d.%m.%Y')} – {b.strftime('%d.%m.%Y')}"
    return {'days': r['days'], 'range': text}


def _label(key):
    return f'{MONTH_SHORT[key[1]]} {key[0]}'


def _people(uids, names):
    """Jedna osoba → imię i nazwisko; więcej → „4 osoby” / „5 osób”."""
    uids = list(uids)
    if len(uids) == 1:
        return names.get(uids[0], '?')
    n = len(uids)
    return f"{n} {'osoby' if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else 'osób'}"


def _base_stats(user_ids, names, totals, extras, leaves):
    """
    Wspólny zestaw wartości (konto indywidualne i firmowe): średnie, sumy, potrącenia, rekordy.
    `names` ({id: imię}) tylko dla konta firmowego — wtedy rekordy zawierają osobę.
    """
    today = date.today()
    this_year, prev_year = today.year, today.year - 1

    def avg(vals):
        return sum(vals) / len(vals) if vals else None

    sal = {k: v['salary'] for k, v in totals.items()}
    ded = {k: v['deductions'] for k, v in totals.items()}
    rates = [e['rate'] for e in extras if e['rate'] and e['rate'] > 0]

    # sumy narastające: od stycznia do końca bieżącego miesiąca (bieżący jako prognoza)
    upto = date(today.year, today.month, pycal.monthrange(today.year, today.month)[1])
    prev_upto = date(upto.year - 1, upto.month, pycal.monthrange(upto.year - 1, upto.month)[1])

    def ytd_block(field):
        cur = _ytd_sum(user_ids, upto.year, upto, field)
        prev = _ytd_sum(user_ids, upto.year - 1, upto, field)
        return {'value': cur, 'prev': prev, 'diff': cur - prev, 'pct': ((cur - prev) / prev * 100) if prev else None}

    def person_record(field, pick):
        rows = [e for e in extras if e[field] > 0] if field != 'salary' else list(extras)
        if not rows:
            return None
        best = pick(rows, key=lambda e: e[field])
        return {'value': best[field], 'label': _label(best['key']) + (' (prognoza)' if best.get('forecast') else ''),
                'name': names.get(best['uid'], '?') if names else None}

    def best_leave(kind):
        runs = [(u, r) for u, r in leaves[kind] if r]
        if not runs:
            return None
        u, r = max(runs, key=lambda x: x[1]['days'])
        return dict(_fmt_range(r), name=names.get(u, '?') if names else None)

    return {
        'avg_this_year': avg([v for k, v in sal.items() if k[0] == this_year]),
        'avg_prev_year': avg([v for k, v in sal.items() if k[0] == prev_year]),
        'avg_all': avg(list(sal.values())),
        'avg_rate': avg(rates),
        'ded_avg_this_year': avg([v for k, v in ded.items() if k[0] == this_year]),
        'ded_avg_prev_year': avg([v for k, v in ded.items() if k[0] == prev_year]),
        'ded_avg_all': avg(list(ded.values())),
        'sum_all': sum(sal.values()), 'ded_sum_all': sum(ded.values()),
        'ytd': ytd_block('salary'), 'ded_ytd': ytd_block('deductions'),
        'ytd_year': upto.year, 'ytd_upto': upto.strftime('%d.%m.%Y'), 'prev_year': upto.year - 1,
        'prev_label': 'w poprzednim roku' if upto.year == today.year else f'w {upto.year - 1}',
        'max_salary': person_record('salary', max),
        'min_salary': person_record('salary', min),
        'max_bonus': person_record('bonus', max),
        'max_overtime': person_record('overtime', max),
        'longest_vacation': best_leave('vacation'),
        'longest_sick': best_leave('sick'),
    }, upto


def _stats(user_ids, totals, extras, leaves):
    """Podsumowanie dla konta indywidualnego (None = brak danych)."""
    if not totals:
        return None
    return _base_stats(user_ids, None, totals, extras, leaves)[0]


def _stats_company(user_ids, names, totals, extras, leaves):
    """Podsumowanie dla konta firmowego: wynagrodzenia i potrącenia zbiorczo, rekordy per pracownik."""
    if not totals:
        return None
    st, upto = _base_stats(user_ids, names, totals, extras, leaves)

    # zwolnienia lekarskie per pracownik i rok (tylko pracownicy z danymi w danym roku)
    def sick_by_year(year):
        days, active = {}, set()
        for e in extras:
            if e['key'][0] == year:
                active.add(e['uid'])
                days[e['uid']] = days.get(e['uid'], 0) + e['sick']
        return {u: days.get(u, 0) for u in active}

    def sick_extreme(year, most):
        d = sick_by_year(year)
        if not d:
            return None
        target = (max if most else min)(d.values())
        if most and target == 0:
            return None
        return {'days': target, 'names': _people([u for u, v in d.items() if v == target], names)}

    st.update({
        'sick_most_cur': sick_extreme(upto.year, True), 'sick_most_prev': sick_extreme(upto.year - 1, True),
        'sick_least_cur': sick_extreme(upto.year, False), 'sick_least_prev': sick_extreme(upto.year - 1, False),
    })
    return st


def _collect(user_ids):
    """
    Sumuje miesiące rozliczeniowe wskazanych kont: {(rok, miesiąc): dict sum}.
    Bieżący (niepełny) miesiąc wchodzi do analizy jako prognoza (patrz _vals);
    przyszłe, planowane miesiące nie wchodzą.
    """
    totals = {}
    extras = []           # rekordy per konto i miesiąc (premia, nadgodziny, stawka)
    leaves = {'vacation': [], 'sick': []}   # najdłuższe serie nieobecności per konto
    for uid in user_ids:
        months, current_key = _months(uid, include_empty_current=False, inherit_config=True)
        upto_now = [m for m in months if (m['year'], m['month']) <= current_key]
        leaves['vacation'].append((uid, _longest_run(upto_now, VACATION_TYPES, uid)))
        leaves['sick'].append((uid, _longest_run(upto_now, SICK_TYPES, uid)))
        for m in upto_now:
            if not m['entries']:
                continue
            s = m['summary']
            v = _vals(m)
            row = {'salary': v['salary'], 'hours': v['hours'],
                   'vacation': s['vacation_days'] + s['on_demand_days'], 'sick': s['sick_days']}
            key = (m['year'], m['month'])
            extras.append({'uid': uid, 'key': key, 'salary': v['salary'], 'deductions': v['deductions'],
                           'sick': s['sick_days'], 'bonus': s['bonus'], 'overtime': s['overtime_hours'],
                           'rate': m['hourly_rate'], 'forecast': m['is_current']})
            t = totals.setdefault(key, {'salary': 0.0, 'hours': 0.0, 'vacation': 0, 'sick': 0, 'deductions': 0.0,
                                        'forecast': False})
            t['deductions'] += v['deductions']
            t['forecast'] = t['forecast'] or m['is_current']
            for k, val in row.items():
                t[k] += val
    return totals, extras, leaves


def _series(totals):
    """Ciągła oś miesięcy od pierwszego do ostatniego z danymi (luki = 0)."""
    if not totals:
        return []
    (y0, m0), (y1, m1) = min(totals), max(totals)
    rows = []
    y, m = y0, m0
    while (y, m) <= (y1, m1):
        t = totals.get((y, m), {'salary': 0.0, 'hours': 0.0, 'vacation': 0, 'sick': 0, 'forecast': False})
        rows.append({
            'label': f'{MONTH_SHORT[m]} {y}',
            'salary': round(t['salary'], 2),
            'hours': round(t['hours'], 2),
            'vacation': t['vacation'],
            'sick': t['sick'],
            'forecast': t['forecast'],
        })
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return rows


@analysis_bp.route('/', methods=['GET'])
@login_required
def index():
    if current_user.account_type not in ('individual', 'company'):
        abort(403)

    is_company = current_user.is_company
    names = {}
    if is_company:
        employees = get_company_employees(current_user.id)
        user_ids = [e.id for e in employees]
        names = {e.id: e.name for e in employees}
        employees_count = len(employees)
    else:
        user_ids = [current_user.id]
        employees_count = None

    totals, extras, leaves = _collect(user_ids)
    rows = _series(totals)
    stats = (_stats_company(user_ids, names, totals, extras, leaves) if is_company
             else _stats(user_ids, totals, extras, leaves))
    return render_template('analysis/index.html', rows=rows, stats=stats,
                           is_company=is_company, employees_count=employees_count)
