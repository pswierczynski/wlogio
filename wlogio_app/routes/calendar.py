"""
calendar.py - Kalendarz: bieżący miesiąc i dwa kolejne, z zaznaczonymi urlopami,
zwolnieniami lekarskimi i świętami.

Dostępny dla kont 'individual' (własne dni) i 'company' (wszyscy pracownicy:
na dzień pokazujemy liczbę osób na urlopie / zwolnieniu). Konto 'employee' nie ma dostępu.
Święta państwowe są liczone algorytmicznie (stałe + zależne od Wielkanocy),
dodatkowo uwzględniamy wpisy typu 'holiday' z rejestru.
"""
import calendar as pycal
from datetime import date, timedelta

from flask import Blueprint, render_template, abort, request, redirect, url_for, flash
from flask_login import login_required, current_user

from wlogio_app import db
from wlogio_app.models import WorkEntry, User, CompanyHoliday
from wlogio_app.routes.dashboard import get_company_employees
from wlogio_app.scope import local_today
from wlogio_app.holidays import polish_holidays, holidays_for, sync_holiday_entries, CUSTOM_HOLIDAY_DEFAULT_NAME
from wlogio_app.badges import BADGE_ICONS, BADGE_COLORS, BADGE_LABELS

calendar_bp = Blueprint('calendar', __name__)

MONTH_NAMES = ['', 'Styczeń', 'Luty', 'Marzec', 'Kwiecień', 'Maj', 'Czerwiec',
               'Lipiec', 'Sierpień', 'Wrzesień', 'Październik', 'Listopad', 'Grudzień']

# rodzaj wpisu → kod badge'a (te same ikony i kolory co na liście pracowników i w Terminalu)
TYPE_CODES = {'vacation': 'U', 'on_demand': 'N', 'unpaid': 'B', 'sick_leave': 'Z',
              'care_leave': 'O', 'force_majeure': 'S', 'child_care': 'D', 'holiday': 'H'}
CODE_ORDER = ['U', 'N', 'B', 'O', 'S', 'D', 'Z', 'H']


def _months_ahead(today, count=3):
    y, m = today.year, today.month
    out = []
    for _ in range(count):
        out.append((y, m))
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out


@calendar_bp.route('/', methods=['GET'])
@login_required
def index():
    if current_user.account_type not in ('individual', 'company'):
        abort(403)

    today = local_today()
    months = _months_ahead(today)
    first = date(months[0][0], months[0][1], 1)
    ly, lm = months[-1]
    last = date(ly, lm, pycal.monthrange(ly, lm)[1])

    is_company = current_user.is_company
    if is_company:
        people = get_company_employees(current_user.id)
    else:
        people = [current_user]
        # Konto indywidualne w zespole: widzi też nieobecności pozostałych członków
        from wlogio_app.routes.welcome import get_user_team
        team = get_user_team(current_user)
        if team:
            people = [current_user] + [m.user for m in team.members if m.user_id != current_user.id]
    group_mode = is_company or len(people) > 1
    names = {p.id: p.name for p in people}

    entries = []
    if names:
        entries = (WorkEntry.query
                   .filter(WorkEntry.user_id.in_(list(names)),
                           WorkEntry.date >= first, WorkEntry.date <= last,
                           WorkEntry.entry_type.in_(list(TYPE_CODES)))
                   .all())

    # {iso: {'holiday': nazwa|None, 'types': {kod badge'a: [imiona]}}}
    days = {}

    def slot(d):
        return days.setdefault(d.isoformat(), {'holiday': None, 'types': {}})

    for y, _ in {(y, m) for y, m in months}:
        for d, name in holidays_for(current_user.id, y).items():
            if first <= d <= last:
                slot(d)['holiday'] = name
    for en in entries:
        s = slot(en.date)
        if en.entry_type == 'holiday':
            s['holiday'] = s['holiday'] or 'Święto'
        else:
            s['types'].setdefault(TYPE_CODES[en.entry_type], []).append(names[en.user_id])

    blocks = []
    for y, m in months:
        weeks = pycal.Calendar(firstweekday=0).monthdatescalendar(y, m)
        blocks.append({
            'title': f'{MONTH_NAMES[m]} {y}',
            'weeks': [[{'date': d, 'iso': d.isoformat(), 'in_month': d.month == m,
                        'today': d == today, 'weekend': d.weekday() >= 5}
                       for d in w] for w in weeks],
        })

    # rodzaje obecne w wyświetlanych miesiącach (do legendy) i dane badge'y
    present = {c for d in days.values() for c in d['types']} | ({'H'} if any(d['holiday'] for d in days.values()) else set())
    legend = [c for c in CODE_ORDER if c in present]
    # panel „Dni wolne firmy” (tylko konto firmowe)
    company_days = None
    if current_user.is_company:
        overrides = (CompanyHoliday.query.filter_by(company_id=current_user.id)
                     .order_by(CompanyHoliday.date).all())
        skipped = {r.date: r for r in overrides if r.kind == 'skip'}
        state = []
        for y in sorted({y for y, _ in months}):
            for d, name in sorted(polish_holidays(y).items()):
                if first <= d <= last:
                    state.append({'iso': d.isoformat(), 'date': d.strftime('%d.%m.%Y'), 'name': name,
                                  'skipped': d in skipped, 'id': skipped[d].id if d in skipped else None})
        company_days = {
            'custom': [{'id': r.id, 'iso': r.date.isoformat(), 'date': r.date.strftime('%d.%m.%Y'),
                        'name': r.name or CUSTOM_HOLIDAY_DEFAULT_NAME}
                       for r in overrides if r.kind == 'add' and r.date >= date(today.year, 1, 1)],
            'state': state,
        }
    badge_meta = {c: {'label': BADGE_LABELS[c], 'color': BADGE_COLORS[c]} for c in CODE_ORDER}
    return render_template('calendar/index.html', blocks=blocks, days=days,
                           is_company=group_mode, total=len(people),
                           badge_icons=BADGE_ICONS, badge_colors=BADGE_COLORS, badge_labels=BADGE_LABELS,
                           badge_meta=badge_meta, legend=legend, code_order=CODE_ORDER,
                           company_days=company_days, today_iso=today.isoformat())


# ---------------------------------------------------------------------------
# Dni wolne firmy (tylko konto firmowe) — zmiany dotyczą wszystkich pracowników
# ---------------------------------------------------------------------------
def _company_only():
    if not current_user.is_authenticated or not current_user.is_company:
        abort(403)


def _parse_day(raw):
    try:
        d = date.fromisoformat((raw or '').strip())
    except ValueError:
        return None
    return d if 2020 <= d.year <= date.today().year + 5 else None


def _back():
    return redirect(url_for('calendar.index'))


@calendar_bp.route('/holidays/add', methods=['POST'])
@login_required
def holiday_add():
    _company_only()
    day = _parse_day(request.form.get('date'))
    name = request.form.get('name', '').strip()[:100] or None
    if not day:
        flash('Podaj poprawną datę.', 'error')
        return _back()
    if day in polish_holidays(day.year):
        flash('Ten dzień jest świętem państwowym — nie trzeba go dodawać (można je wyłączyć na liście poniżej).', 'error')
        return _back()
    if CompanyHoliday.query.filter_by(company_id=current_user.id, date=day).first():
        flash('Ten dzień jest już ustawiony jako dzień wolny.', 'error')
        return _back()
    db.session.add(CompanyHoliday(company_id=current_user.id, date=day, name=name, kind='add'))
    db.session.flush()
    n = sync_holiday_entries(current_user.id, day, True)
    db.session.commit()
    flash(f'Dodano dzień wolny {day.strftime("%d.%m.%Y")} (nowe wpisy świąt: {n}).', 'success')
    return _back()


@calendar_bp.route('/holidays/<int:hid>/edit', methods=['POST'])
@login_required
def holiday_edit(hid):
    _company_only()
    row = CompanyHoliday.query.filter_by(id=hid, company_id=current_user.id, kind='add').first_or_404()
    day = _parse_day(request.form.get('date'))
    name = request.form.get('name', '').strip()[:100] or None
    if not day:
        flash('Podaj poprawną datę.', 'error')
        return _back()
    old = row.date
    if day != old:
        if day in polish_holidays(day.year) or \
                CompanyHoliday.query.filter_by(company_id=current_user.id, date=day).first():
            flash('Ten dzień jest już świętem lub dniem wolnym.', 'error')
            return _back()
        row.date = day
        db.session.flush()
        sync_holiday_entries(current_user.id, old, False)
        sync_holiday_entries(current_user.id, day, True)
    row.name = name
    db.session.commit()
    flash('Zapisano zmiany dnia wolnego.', 'success')
    return _back()


@calendar_bp.route('/holidays/<int:hid>/delete', methods=['POST'])
@login_required
def holiday_delete(hid):
    """Usuwa dodatkowy dzień wolny albo przywraca wyłączone święto państwowe."""
    _company_only()
    row = CompanyHoliday.query.filter_by(id=hid, company_id=current_user.id).first_or_404()
    day, kind = row.date, row.kind
    db.session.delete(row)
    db.session.flush()
    sync_holiday_entries(current_user.id, day, kind == 'skip')
    db.session.commit()
    flash(('Przywrócono święto ' if kind == 'skip' else 'Usunięto dzień wolny ') + day.strftime('%d.%m.%Y') + '.', 'success')
    return _back()


@calendar_bp.route('/holidays/disable', methods=['POST'])
@login_required
def holiday_disable():
    """Wyłącza święto państwowe w firmie (dzień staje się zwykłym dniem pracy)."""
    _company_only()
    day = _parse_day(request.form.get('date'))
    if not day or day not in polish_holidays(day.year):
        flash('To nie jest święto państwowe.', 'error')
        return _back()
    if not CompanyHoliday.query.filter_by(company_id=current_user.id, date=day).first():
        db.session.add(CompanyHoliday(company_id=current_user.id, date=day, kind='skip'))
        db.session.flush()
        sync_holiday_entries(current_user.id, day, False)
        db.session.commit()
    flash(f'Wyłączono święto {day.strftime("%d.%m.%Y")} — wpisy „Święto” pracowników z tego dnia usunięto.', 'success')
    return _back()
