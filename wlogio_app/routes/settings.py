import os
from datetime import date
from sqlalchemy.orm import selectinload
from flask import Blueprint, render_template, redirect, url_for, flash, request
from flask_login import login_required, current_user
from decimal import Decimal

from wlogio_app import db
from wlogio_app.models import MonthConfig, MonthDeduction, VacationBalance, User, HIDEABLE_TYPES
from wlogio_app.periods import MAX_START_DAY
from wlogio_app.scope import get_effective_user, require_effective_user, local_today
from wlogio_app.calculator import (
    resolver_for_user,
    get_working_days_in_billing_period_from_config,
    get_or_create_vacation_balance,
    effective_carry,
    _get_config_value,
    DEFAULT_BILLING_START_DAY, get_billing_period_range, get_billing_period_dates,
    DEFAULT_ROUND_MINUTES, DEFAULT_OVERTIME_RATE,
    DEFAULT_OFFDAY_RATE, DEFAULT_HOURS_PER_DAY,
    DEFAULT_PAID_BREAK_MINUTES,
)

settings_bp = Blueprint('settings', __name__)

MONTH_NAMES = {
    1: 'Styczeń', 2: 'Luty', 3: 'Marzec', 4: 'Kwiecień',
    5: 'Maj', 6: 'Czerwiec', 7: 'Lipiec', 8: 'Sierpień',
    9: 'Wrzesień', 10: 'Październik', 11: 'Listopad', 12: 'Grudzień'
}

ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}
MAX_FILE_SIZE = 5 * 1024 * 1024  # 5MB


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def detect_image_type(data):
    """
    Rozpoznaje format obrazu po zawartości pliku (a nie po nazwie czy nagłówku MIME wysłanym przez klienta).
    Zwraca (rozszerzenie, content_type) albo None, jeśli to nie jest PNG/JPEG/GIF/WebP.
    """
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png', 'image/png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'jpg', 'image/jpeg'
    if data[:6] in (b'GIF87a', b'GIF89a'):
        return 'gif', 'image/gif'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'webp', 'image/webp'
    return None


def upload_avatar_to_supabase(file_data, user_id, filename, content_type):
    import requests
    supabase_url = os.environ.get('SUPABASE_URL', '').rstrip('/')
    service_key = os.environ.get('SUPABASE_SERVICE_KEY', '')
    bucket = 'avatars'

    if not supabase_url or not service_key:
        return None, 'Brak konfiguracji SUPABASE_URL lub SUPABASE_SERVICE_KEY'

    headers = {
        'Authorization': f'Bearer {service_key}',
        'apikey': service_key,
    }

    # Usuń stare pliki we wszystkich rozszerzeniach
    for ext in ('jpg', 'jpeg', 'png', 'gif', 'webp'):
        requests.delete(
            f'{supabase_url}/storage/v1/object/{bucket}/{user_id}.{ext}',
            headers=headers
        )

    upload_headers = {**headers, 'Content-Type': content_type, 'x-upsert': 'true'}

    # Próbuj PUT, fallback POST
    for method in ('PUT', 'POST'):
        r = getattr(requests, method.lower())(
            f'{supabase_url}/storage/v1/object/{bucket}/{filename}',
            headers=upload_headers,
            data=file_data
        )
        if r.status_code in (200, 201):
            return f'{supabase_url}/storage/v1/object/public/{bucket}/{filename}', None

    return None, f'HTTP {r.status_code}: {r.text[:200]}'


def delete_avatar_from_supabase(user_id):
    import requests
    supabase_url = os.environ.get('SUPABASE_URL', '').rstrip('/')
    service_key = os.environ.get('SUPABASE_SERVICE_KEY', '')
    bucket = 'avatars'

    if not supabase_url or not service_key:
        return False

    headers = {
        'Authorization': f'Bearer {service_key}',
        'apikey': service_key,
    }

    deleted = False
    for ext in ('jpg', 'jpeg', 'png', 'gif', 'webp'):
        r = requests.delete(
            f'{supabase_url}/storage/v1/object/{bucket}/{user_id}.{ext}',
            headers=headers
        )
        if r.status_code in (200, 204):
            deleted = True
    return deleted


def _user_terminals(user):
    """
    Terminale przypisane do konta (tylko podgląd w „Moje konto"). Odporne na brak tabeli
    `terminals` (przed uruchomieniem migracji SQL): wtedy zwraca pustą listę, a „Moje konto"
    działa normalnie, tylko bez bloku „Moje terminale".
    """
    if user.account_type not in ('individual', 'company'):
        return []
    try:
        return list(user.terminals)
    except Exception:       # np. ProgrammingError / OperationalError — brak tabeli
        db.session.rollback()
        return []


@settings_bp.route('/')
@login_required
def index():
    # Konto firmowe samo nie ma własnej konfiguracji miesięcy/urlopów —
    # ta zakładka zostaje na razie pusta (opis docelowego zachowania ma
    # przyjść później); dotyczy wyłącznie kont indywidualnych/pracowniczych.
    if current_user.is_company:
        return render_template('settings/index.html', company_settings=True,
                               company_placeholder=False, HIDEABLE_TYPES=HIDEABLE_TYPES)

    configs = (
        MonthConfig.query
        .filter_by(user_id=current_user.id)
        .options(selectinload(MonthConfig.deductions))
        .order_by(MonthConfig.billing_year.desc(), MonthConfig.billing_month.desc())
        .all()
    )
    balance = get_or_create_vacation_balance(current_user.id, db.session)
    vacation_total_now = effective_carry(balance, db.session) + balance.vacation_total - balance.carry_over
    today = local_today()
    current_year, current_month = resolver_for_user(current_user.id).key_for(today)[:2]
    return render_template('settings/index.html', configs=configs, balance=balance, vacation_total_now=vacation_total_now,
                           current_year=current_year, current_month=current_month, today=today,
                           MONTH_NAMES=MONTH_NAMES, company_placeholder=False,
                           hide_amounts=current_user.amounts_hidden,
                           HIDEABLE_TYPES=HIDEABLE_TYPES)


def _save_visible_types():
    """Zapisuje widoczność rodzajów dni (zaznaczone = widoczne) dla zalogowanego konta."""
    from wlogio_app.models import HIDEABLE_TYPES
    visible = set(request.form.getlist('visible_types'))
    hidden = [k for k, _ in HIDEABLE_TYPES if k not in visible]
    current_user.hidden_entry_types = ','.join(hidden) or None


@settings_bp.route('/visibility', methods=['POST'])
@login_required
def visibility():
    """Konto indywidualne: wybór widocznych rodzajów dni/urlopów."""
    if current_user.account_type == 'employee':
        flash('Pracownik nie może zmieniać ustawień konfiguracji.', 'error')
        return redirect(url_for('settings.index'))
    _save_visible_types()
    db.session.commit()
    flash('Ustawienia zostały zapisane.', 'success')
    return redirect(url_for('settings.index'))


@settings_bp.route('/company', methods=['POST'])
@login_required
def company_settings():
    """Ustawienia konta firmowego: ukrywanie kwot oraz zakres edycji dni przez pracowników."""
    if not current_user.is_company:
        return redirect(url_for('settings.index'))
    current_user.hide_amounts_from_employees = request.form.get('hide_amounts_from_employees') == 'on'
    _save_visible_types()
    mode = request.form.get('employee_entry_mode', 'terminal')
    current_user.employee_entry_mode = mode if mode in ('full', 'today', 'terminal') else 'terminal'
    current_user.employee_future_leave = (
        current_user.employee_entry_mode != 'full'
        and request.form.get('employee_future_leave') == 'on'
    )
    # Praca zdalna w panelu w bieżącym dniu — opcja tylko dla trybu "tylko terminal"
    current_user.employee_remote_today = (
        current_user.employee_entry_mode == 'terminal'
        and request.form.get('employee_remote_today') == 'on'
    )
    db.session.commit()
    flash('Ustawienia zostały zapisane.', 'success')
    return redirect(url_for('settings.index'))


def _settings_home():
    """Powrót z podstron edycji: dla konta firmowego — ustawienia wybranego pracownika."""
    if current_user.is_company:
        target = get_effective_user()
        if target is not None:
            return url_for('dashboard.employee_settings', employee_id=target.id)
    return None


def apply_profile_action(target, is_self):
    """
    Wykonuje akcję profilu (avatar/imię/hasło) na koncie `target`, na
    podstawie request.form / request.files — współdzielone przez
    settings.profile (edycja własnego konta) i dashboard.employee_profile
    (administrator konta firmowego edytujący wybranego pracownika).
    """
    action = request.form.get('action')

    if action == 'upload_avatar':
        if 'avatar' not in request.files:
            flash('Nie wybrano pliku.', 'error')
            return

        file = request.files['avatar']
        if not file or file.filename == '':
            flash('Nie wybrano pliku.', 'error')
            return

        if not allowed_file(file.filename):
            flash('Dozwolone formaty: PNG, JPG, GIF, WebP.', 'error')
            return

        file_data = file.read()
        if len(file_data) > MAX_FILE_SIZE:
            flash('Plik jest za duży (max 5MB).', 'error')
            return

        # Format i content-type ustalane po zawartości pliku — nagłówek MIME od klienta jest ignorowany
        detected = detect_image_type(file_data)
        if not detected:
            flash('Plik nie jest prawidłowym obrazem (PNG, JPG, GIF lub WebP).', 'error')
            return
        ext, content_type = detected
        filename = f'{target.id}.{ext}'

        url, error = upload_avatar_to_supabase(file_data, target.id, filename, content_type)

        if url:
            target.avatar = url
            db.session.commit()
            flash('Zdjęcie profilowe zaktualizowane.', 'success')
        else:
            flash(f'Błąd wgrywania zdjęcia: {error}', 'error')

    elif action == 'delete_avatar':
        if target.avatar:
            delete_avatar_from_supabase(target.id)
            target.avatar = None
            db.session.commit()
            flash('Zdjęcie profilowe usunięte.', 'success')
        else:
            flash('Brak zdjęcia do usunięcia.', 'error')

    elif action == 'update_name':
        name = request.form.get('name', '').strip()
        if name:
            target.name = name
            db.session.commit()
            flash('Imię i nazwisko zaktualizowane.', 'success')

    elif action == 'change_password':
        new_password = request.form.get('new_password', '')
        new_password2 = request.form.get('new_password2', '')

        # Przy edycji własnego konta wymagane jest aktualne hasło; admin
        # konta firmowego resetuje hasło pracownika bez jego znajomości.
        if is_self and not target.check_password(request.form.get('current_password', '')):
            flash('Nieprawidłowe aktualne hasło.', 'error')
        elif len(new_password) < 6:
            flash('Nowe hasło musi mieć minimum 6 znaków.', 'error')
        elif new_password != new_password2:
            flash('Nowe hasła nie są identyczne.', 'error')
        elif target.check_terminal_password(new_password):
            flash('Hasło do panelu musi być inne niż hasło do terminala.', 'error')
        else:
            target.set_password(new_password)
            db.session.commit()
            flash('Hasło zmienione.', 'success')

    elif action == 'regenerate_pin':
        # Losowy nowy PIN: konto indywidualne dla siebie albo konto firmowe dla swojego
        # pracownika (is_self=False wywołuje wyłącznie dashboard.employee_profile po
        # sprawdzeniu, że pracownik należy do firmy). Pracownik i konto firmowe — nie.
        allowed = (is_self and target.account_type == 'individual') or \
                  (not is_self and target.account_type == 'employee')
        if not allowed:
            flash('Brak uprawnień do zmiany PIN-u.', 'error')
        else:
            target.generate_pin()
            db.session.commit()
            flash('PIN zmieniony na nowy, losowy.', 'success')

    elif action == 'change_terminal_password':
        # Tylko własne konto indywidualne/firmowe (pracownik nie ma terminala).
        new_password = request.form.get('new_terminal_password', '')
        new_password2 = request.form.get('new_terminal_password2', '')

        if not is_self or target.account_type not in ('individual', 'company'):
            flash('Brak uprawnień do zmiany hasła terminala.', 'error')
        elif not target.check_password(request.form.get('current_password', '')):
            flash('Nieprawidłowe hasło do panelu.', 'error')
        elif len(new_password) < 6:
            flash('Hasło do terminala musi mieć minimum 6 znaków.', 'error')
        elif new_password != new_password2:
            flash('Hasła do terminala nie są identyczne.', 'error')
        elif target.check_password(new_password):
            flash('Hasło do terminala musi być inne niż hasło do panelu pracy.', 'error')
        else:
            target.set_terminal_password(new_password)
            db.session.commit()
            flash('Hasło do terminala zmienione.', 'success')


@settings_bp.route('/profile', methods=['GET', 'POST'])
@login_required
def profile():
    """
    "Moje konto" — dotyczy zawsze zalogowanego konta (indywidualnego,
    firmowego albo pracowniczego), nigdy wybranego pracownika. Ustawienia
    konkretnego pracownika edytuje się przez dashboard.employee_profile
    (przyciski na liście pracowników).
    """
    if request.method == 'POST':
        if current_user.account_type == 'employee':
            flash('Twoje konto ma tylko podgląd — zmiany wprowadza administrator konta firmowego.', 'error')
            return redirect(url_for('settings.profile'))

        apply_profile_action(current_user, is_self=True)
        return redirect(url_for('settings.profile'))

    back_url = url_for('dashboard.index', list=1) if current_user.is_company else None
    return render_template('settings/profile.html', profile_user=current_user, is_self=True,
                           terminals=_user_terminals(current_user),
                           back_url=back_url)


@settings_bp.route('/month/<int:year>/<int:month>', methods=['GET', 'POST'])
@login_required
def month_config(year, month):
    if current_user.account_type == 'employee':
        flash('Pracownik nie może zmieniać ustawień konfiguracji.', 'error')
        return redirect(url_for('settings.index'))
    if request.method == 'POST':
        target, resp = require_effective_user()
        if resp:
            return resp
    else:
        target = get_effective_user()
        if target is None:
            flash('Najpierw wybierz pracownika z listy.', 'error')
            return redirect(url_for('dashboard.index'))

    config = MonthConfig.query.filter_by(
        user_id=target.id, billing_year=year, billing_month=month
    ).first_or_404()

    if request.method == 'POST':
        try:
            # Podstawowe pola
            salary_type = request.form.get('salary_type', 'hourly')
            if salary_type != 'fixed':
                config.hourly_rate = Decimal(request.form.get('hourly_rate', '0').replace(',', '.'))
                config.fixed_salary = None
            bonus_str = request.form.get('bonus', '0').replace(',', '.').strip()
            config.bonus = Decimal(bonus_str) if bonus_str else Decimal('0')
            config.notes = request.form.get('notes', '').strip() or None

            # Nowe pola rozszerzonej konfiguracji
            start_day = int(request.form.get('billing_start_day', 1))
            if not 1 <= start_day <= MAX_START_DAY:
                raise ValueError(f'Pierwszy dzień okresu rozliczeniowego musi mieścić się w zakresie 1–{MAX_START_DAY}.')
            old_start_day = config.billing_start_day
            config.billing_start_day  = start_day
            config.round_minutes      = int(request.form.get('round_minutes', 15))
            config.overtime_rate      = int(request.form.get('overtime_rate', 100))
            config.offday_rate        = int(request.form.get('offday_rate', 100))
            sick_str = request.form.get('sick_pay_percent', '').replace(',', '.').strip()
            if sick_str:
                sick_val = Decimal(sick_str)
                if sick_val < 0 or sick_val > 100:
                    raise ValueError('Stawka chorobowego musi mieścić się w zakresie 0–100%.')
                config.sick_pay_percent = sick_val
            else:
                config.sick_pay_percent = None
            config.hours_per_day      = Decimal(request.form.get('hours_per_day', '8').replace(',', '.'))
            config.paid_break_minutes = int(request.form.get('paid_break_minutes', 15))

            # Dni robocze — checkboxy
            work_days_selected = request.form.getlist('work_days')
            config.work_days = ','.join(sorted(work_days_selected)) if work_days_selected else '0,1,2,3,4'

            # Przelicz expected_hours wg nowych ustawień
            working_days = get_working_days_in_billing_period_from_config(year, month, config)
            config.expected_hours = Decimal(str(float(config.hours_per_day) * working_days))

            # Wynagrodzenie stałe: stawka godzinowa wyliczana z wynagrodzenia i wymaganych godzin
            if salary_type == 'fixed':
                fixed = Decimal(request.form.get('fixed_salary', '0').replace(',', '.') or '0')
                if fixed < 0:
                    raise ValueError('Wynagrodzenie nie może być ujemne.')
                config.fixed_salary = fixed
                config.hourly_rate = (
                    (fixed / config.expected_hours).quantize(Decimal('0.01'))
                    if config.expected_hours and config.expected_hours > 0 else Decimal('0')
                )

            # Potrącenia — rekordy w kolejności z formularza (kolejność wpływa na wyliczenie)
            new_deductions = []
            for name, kind, value in zip(request.form.getlist('ded_name'),
                                         request.form.getlist('ded_kind'),
                                         request.form.getlist('ded_value')):
                name, value = name.strip(), value.replace(',', '.').strip()
                if not name and not value:
                    continue   # pusty wiersz — pomijamy
                if not name:
                    raise ValueError('Podaj nazwę potrącenia.')
                if kind not in ('fixed', 'percent'):
                    raise ValueError('Nieprawidłowy rodzaj potrącenia.')
                amount = Decimal(value or '0')
                if amount < 0:
                    raise ValueError('Potrącenie nie może być ujemne.')
                if kind == 'percent' and amount > 100:
                    raise ValueError('Potrącenie procentowe nie może przekraczać 100%.')
                new_deductions.append(MonthDeduction(
                    position=len(new_deductions), name=name[:100], kind=kind, value=amount))
            config.deductions = new_deductions

            db.session.commit()
            if start_day != old_start_day:
                # zmiana pierwszego dnia przesuwa granice okresów — dni trafiają do właściwych okresów
                from wlogio_app.routes.entries import rekey_user_entries
                rekey_user_entries(config.user_id)
            flash('Konfiguracja miesiąca zapisana.', 'success')
            return redirect(url_for('dashboard.index'))
        except Exception as e:
            flash(f'Błąd: {e}', 'error')
            return redirect(url_for('settings.month_config', year=year, month=month))

    # GET — oblicz aktualną liczbę dni roboczych wg bieżących ustawień
    working_days   = get_working_days_in_billing_period_from_config(year, month, config)
    expected_hours = float(_get_config_value(config, 'hours_per_day', DEFAULT_HOURS_PER_DAY)) * working_days

    # Aktualna lista dni roboczych jako zbiór stringów dla checkboxów
    work_days_set = set(str(d) for d in config.work_days_list()) if config.work_days else {'0','1','2','3','4'}

    rng = get_billing_period_range(config.user_id, year, month, config.billing_start_day)
    period_text = f"{rng[0].strftime('%d.%m.%Y')} – {rng[1].strftime('%d.%m.%Y')}" if rng else '—'
    return render_template('settings/month_config.html',
                           config=config, period_text=period_text,
                           expected_hours=expected_hours,
                           working_days=working_days,
                           work_days_set=work_days_set,
                           deductions=[{'name': d.name, 'kind': d.kind, 'value': str(d.value)}
                                       for d in config.deductions],
                           MONTH_NAMES=MONTH_NAMES,
                           settings_home=_settings_home())


@settings_bp.route('/vacation', methods=['GET', 'POST'])
@login_required
def vacation_balance():
    if current_user.account_type == 'employee':
        flash('Pracownik nie może zmieniać ustawień konfiguracji.', 'error')
        return redirect(url_for('settings.index'))
    if request.method == 'POST':
        target, resp = require_effective_user()
        if resp:
            return resp
    else:
        target = get_effective_user()
        if target is None:
            flash('Najpierw wybierz pracownika z listy.', 'error')
            return redirect(url_for('dashboard.index'))

    balance = get_or_create_vacation_balance(target.id, db.session)

    if request.method == 'POST':
        try:
            balance.vacation_total = int(request.form.get('vacation_total', 26))
            balance.on_demand_total = int(request.form.get('on_demand_total', 4))
            balance.remote_total = int(request.form.get('remote_total', 24))
            balance.care_leave_total = int(request.form.get('care_leave_total', 5))
            balance.force_majeure_total = int(request.form.get('force_majeure_total', 2))
            balance.child_care_total = int(request.form.get('child_care_total', 2))
            db.session.commit()
            flash('Limity urlopów zapisane.', 'success')
            return redirect(url_for('dashboard.index'))
        except Exception as e:
            flash(f'Błąd: {e}', 'error')
            return redirect(url_for('settings.vacation_balance'))

    return render_template('settings/vacation_balance.html', balance=balance,
                           carry=effective_carry(balance, db.session),
                           settings_home=_settings_home())


@settings_bp.route('/working-days-preview', methods=['POST'])
@login_required
def working_days_preview():
    """
    Endpoint AJAX — zwraca liczbę dni roboczych dla podanych parametrów.
    Używany przez formularz month_config.html do live-preview.
    """
    from flask import jsonify
    from wlogio_app.calculator import get_working_days_in_billing_period

    data = request.get_json()
    try:
        year      = int(data.get('year', 0))
        month     = int(data.get('month', 0))
        start_day = max(1, min(int(data.get('start_day', 1)), MAX_START_DAY))
        work_days = data.get('work_days', ['0','1','2','3','4'])
        work_days_ints = [int(d) for d in work_days]

        target, _resp = require_effective_user()
        uid = target.id if target else None
        rng = get_billing_period_range(uid, year, month, start_day) if uid \
            else get_billing_period_dates(year, month, start_day)
        working_days = get_working_days_in_billing_period(
            year, month, start_day=start_day, work_days=work_days_ints, user_id=uid)
        return jsonify({'ok': True, 'working_days': working_days,
                        'date_from': rng[0].strftime('%d.%m.%Y') if rng else None,
                        'date_to': rng[1].strftime('%d.%m.%Y') if rng else None})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
