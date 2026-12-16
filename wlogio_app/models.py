from datetime import datetime, date
from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash
import random
from wlogio_app import db


ACCOUNT_TYPES = ('individual', 'company', 'employee')

# Maks. długość notatki dnia — notatka z bieżącego dnia widoczna jest w Terminalu
# pracy jako chmurka przy zdjęciu, więc musi być krótka.
NOTE_MAX_LENGTH = 40
# Rodzaje dni/urlopów, które można ukryć w panelu pracy (praca zwykła nie jest ukrywalna).
HIDEABLE_TYPES = [
    ('vacation', 'Urlop'),
    ('on_demand', 'Urlop na żądanie'),
    ('remote', 'Praca zdalna'),
    ('care_leave', 'Urlop opiekuńczy'),
    ('force_majeure', 'Siła wyższa'),
    ('child_care', 'Opieka nad dzieckiem'),
    ('unpaid', 'Urlop bezpłatny'),
    ('sick_leave', 'Zwolnienie lekarskie'),
]

ACCOUNT_TYPE_LABELS = {
    'individual': 'Indywidualne',
    'company':    'Firmowe',
    'employee':   'Pracownicze',
}
# Typy dostępne do wyboru podczas rejestracji — 'employee' nadawane jest
# wyłącznie ręcznie/niezależnie od samodzielnej rejestracji.
REGISTRATION_ACCOUNT_TYPES = ('individual', 'company')

# Wielkość firmy (konto 'company') -> maksymalna liczba kont pracowniczych.
COMPANY_SIZES = ('small', 'medium', 'large')
COMPANY_SIZE_LIMITS = {'small': 10, 'medium': 50, 'large': 100}
COMPANY_SIZE_LABELS = {'small': 'mała', 'medium': 'średnia', 'large': 'duża'}
DEFAULT_COMPANY_SIZE = 'small'


class User(UserMixin, db.Model):
    __tablename__ = 'users'

    id = db.Column(db.Integer, primary_key=True)
    # Konta 'individual' / 'company' logują się emailem; konto 'employee'
    # nie ma (i nie wymaga) adresu email — stąd nullable=True.
    email = db.Column(db.String(255), unique=True, nullable=True, index=True)
    # Login — wyłącznie dla kont 'employee', nadawany przez administratora
    # konta firmowego (zamiast adresu email).
    login = db.Column(db.String(50), unique=True, nullable=True, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    # Osobne hasło do Terminalu pracy (konta 'individual' / 'company'); musi
    # być inne niż hasło do panelu. NULL = terminal niedostępny do ustawienia hasła.
    terminal_password_hash = db.Column(db.String(255), nullable=True)
    name = db.Column(db.String(100), nullable=True)
    is_active = db.Column(db.Boolean, default=True)
    pin = db.Column(db.String(4), nullable=True)
    avatar = db.Column(db.Text, nullable=True)
    # 'individual' / 'company' — wybierane przy rejestracji;
    # 'employee' — konto pracownicze, nadawane niezależnie od rejestracji
    # (patrz ACCOUNT_TYPES / ACCOUNT_TYPE_LABELS).
    account_type = db.Column(db.String(20), nullable=False, default='employee')
    # Wyłącznie dla kont 'employee' — id konta 'company', do którego należą.
    company_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True, index=True)
    # Wyłącznie dla kont 'company' — 'small' / 'medium' / 'large'
    # (limit pracowników: patrz COMPANY_SIZE_LIMITS). NULL traktowany jak 'small'.
    company_size = db.Column(db.String(10), nullable=True)
    # Ustawienie konta firmowego: ukrywa kwoty pieniężne w panelu pracy kont pracowników.
    # Ustawienia konta firmowego: zakres edycji dni przez pracowników.
    #   'full'     - pełna funkcjonalność (dodawanie/edycja/usuwanie dni)
    #   'today'    - tylko bieżący dzień
    #   'terminal' - brak edycji w panelu pracy (tylko przyciski w terminalu)
    # employee_future_leave: dla 'today'/'terminal' pozwala dodawać dni inne niż praca
    # (urlopy, zwolnienia...) od bieżącego dnia w przyszłość.
    # Domyślnie: tylko terminal + zezwolenie na urlopy/zwolnienia w przyszłość.
    # Ukryte rodzaje dni/urlopów (CSV kluczy z HIDEABLE_TYPES) — ustawienie konta
    # indywidualnego lub firmowego (pracownicy dziedziczą po firmie).
    hidden_entry_types = db.Column(db.String(200), nullable=True)
    # Kolumny dotyczą tylko kont firmowych (NULL = ustawienia domyślne: 'terminal' + True).
    # Konta pracownicze czytają wartość z konta firmy, konta indywidualne mają zawsze pełne prawa.
    employee_entry_mode = db.Column(db.String(10), nullable=True)
    # Tylko konta 'company': pracownik może w panelu dodać pracę zdalną w bieżącym dniu
    # (dotyczy trybu 'tylko terminal'). NULL = False.
    employee_remote_today = db.Column(db.Boolean, nullable=True)
    employee_future_leave = db.Column(db.Boolean, nullable=True)
    hide_amounts_from_employees = db.Column(db.Boolean, nullable=False, default=False,
                                            server_default=db.false())
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # Konto firmowe -> jego konta pracownicze (self-referencyjna relacja).
    employees = db.relationship(
        'User',
        backref=db.backref('company', remote_side=[id]),
        foreign_keys=[company_id],
        order_by='User.name',
    )

    work_entries = db.relationship('WorkEntry', backref='user', lazy='dynamic',
                                   cascade='all, delete-orphan')
    month_configs = db.relationship('MonthConfig', backref='user', lazy='dynamic',
                                    cascade='all, delete-orphan')
    vacation_balances = db.relationship('VacationBalance', backref='user', lazy='dynamic',
                                        cascade='all, delete-orphan')
    trash_entries = db.relationship('TrashEntry', backref='user', lazy='dynamic',
                                    cascade='all, delete-orphan')

    def set_password(self, password):
        self.password_hash = generate_password_hash(password, method='pbkdf2:sha256')

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    def set_terminal_password(self, password):
        self.terminal_password_hash = generate_password_hash(password, method='pbkdf2:sha256')

    def check_terminal_password(self, password):
        if not self.terminal_password_hash:
            return False
        return check_password_hash(self.terminal_password_hash, password)

    def generate_pin(self):
        """Losuje 4-cyfrowy PIN (1000–9999), zawsze inny niż dotychczasowy."""
        old = self.pin
        new = str(random.randint(1000, 9999))
        while new == old:
            new = str(random.randint(1000, 9999))
        self.pin = new
        return self.pin

    @property
    def is_individual(self):
        return self.account_type == 'individual'

    @property
    def is_company(self):
        return self.account_type == 'company'

    @property
    def is_employee_account(self):
        return self.account_type == 'employee'

    @property
    def hidden_types(self):
        """Zbiór ukrytych rodzajów dni dla tego konta (pracownik: wg ustawień firmy)."""
        source = self
        if self.is_employee_account and self.company_id:
            source = User.query.get(self.company_id) or self
        raw = source.hidden_entry_types or ''
        valid = {k for k, _ in HIDEABLE_TYPES}
        return {k for k in raw.split(',') if k in valid}

    @property
    def entry_policy(self):
        """(tryb, zgoda_na_przyszle_urlopy) dla konta pracowniczego; inne konta: pełne prawa."""
        if not self.is_employee_account or not self.company_id:
            return ('full', False)
        company = User.query.get(self.company_id)
        if not company:
            return ('full', False)
        mode = company.employee_entry_mode if company.employee_entry_mode in ('full', 'today', 'terminal') else 'terminal'
        future = True if company.employee_future_leave is None else bool(company.employee_future_leave)
        return (mode, future)

    @property
    def remote_today_allowed(self):
        """Czy konto pracownicze może w panelu dodać pracę zdalną w bieżącym dniu mimo trybu 'tylko terminal'."""
        if not self.is_employee_account or not self.company_id:
            return False
        company = User.query.get(self.company_id)
        return bool(company and company.employee_remote_today)

    @property
    def amounts_hidden(self):
        """True, gdy konto pracownicze nie ma widzieć kwot (decyduje ustawienie firmy)."""
        if not self.is_employee_account or not self.company_id:
            return False
        company = User.query.get(self.company_id)
        return bool(company and company.hide_amounts_from_employees)

    @property
    def effective_company_size(self):
        if not self.is_company:
            return None
        return self.company_size if self.company_size in COMPANY_SIZE_LIMITS else DEFAULT_COMPANY_SIZE

    @property
    def employee_limit(self):
        """Maks. liczba pracowników dla konta firmowego (None dla pozostałych)."""
        size = self.effective_company_size
        return COMPANY_SIZE_LIMITS[size] if size else None

    @property
    def account_type_label(self):
        """Pełna nazwa rodzaju konta, np. 'konto firmowe - firma mała'."""
        if self.is_company:
            return 'konto firmowe - firma ' + COMPANY_SIZE_LABELS[self.effective_company_size]
        if self.is_employee_account:
            return 'konto pracownicze'
        return 'konto indywidualne'

    def __repr__(self):
        return f'<User {self.email or self.login}>'


TRASH_RETENTION_DAYS = 30


class WorkEntry(db.Model):
    """
    Pojedynczy dzień w rejestrze.
    entry_type: 'work', 'vacation', 'on_demand', 'unpaid', 'holiday', 'sick_leave'

    Przerwy (breaks): format "HH:MM-HH:MM;HH:MM-HH:MM" — wiele przerw oddzielonych ';'.
    Każda przerwa musi mieścić się w przedziale time_start..time_end i nie nachodzić
    na inne przerwy. Suma czasu wszystkich przerw - 15 min = nadprogramowa przerwa.
    Patrz wlogio_app.calculator.parse_breaks() / format_breaks().
    """
    __tablename__ = 'work_entries'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    date = db.Column(db.Date, nullable=False)
    billing_year = db.Column(db.Integer, nullable=False)
    billing_month = db.Column(db.Integer, nullable=False)
    entry_type = db.Column(db.String(20), nullable=False, default='work')

    time_start = db.Column(db.Time, nullable=True)
    time_end = db.Column(db.Time, nullable=True)

    # Wiele przerw jako string "HH:MM-HH:MM;HH:MM-HH:MM"
    breaks = db.Column(db.Text, nullable=True)

    extra_break_minutes = db.Column(db.Integer, default=0)
    hours_worked = db.Column(db.Numeric(5, 2), nullable=False, default=0)
    hours_billed = db.Column(db.Numeric(5, 2), nullable=False, default=8)

    vacation_day_number = db.Column(db.Integer, nullable=True)
    # Rok puli urlopowej, z której pobrano dzień (NULL = rok daty wpisu; ustawiane przy zapożyczeniu z następnego roku)
    pool_year = db.Column(db.Integer, nullable=True)
    is_remote = db.Column(db.Boolean, default=False)
    remote_trip_number = db.Column(db.Integer, nullable=True)
    notes = db.Column(db.String(500), nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('user_id', 'date', name='uq_user_date'),
        db.Index('ix_user_billing', 'user_id', 'billing_year', 'billing_month'),
    )

    def __repr__(self):
        return f'<WorkEntry {self.date} [{self.entry_type}] {self.hours_billed}h>'


class TrashEntry(db.Model):
    """
    Kosz: kopia usuniętego dnia (WorkEntry). Osobna tabela zamiast flagi
    „usunięty", dzięki temu nie blokuje unikalności (user_id, date) i żadne
    zapytanie o WorkEntry nie musi pomijać usuniętych dni.
    Wpisy starsze niż TRASH_RETENTION_DAYS są kasowane automatycznie.
    """
    __tablename__ = 'trash_entries'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    deleted_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    date = db.Column(db.Date, nullable=False)
    billing_year = db.Column(db.Integer, nullable=False)
    billing_month = db.Column(db.Integer, nullable=False)
    entry_type = db.Column(db.String(20), nullable=False, default='work')
    time_start = db.Column(db.Time, nullable=True)
    time_end = db.Column(db.Time, nullable=True)
    breaks = db.Column(db.Text, nullable=True)
    extra_break_minutes = db.Column(db.Integer, default=0)
    hours_worked = db.Column(db.Numeric(5, 2), nullable=False, default=0)
    hours_billed = db.Column(db.Numeric(5, 2), nullable=False, default=8)
    vacation_day_number = db.Column(db.Integer, nullable=True)
    pool_year = db.Column(db.Integer, nullable=True)
    is_remote = db.Column(db.Boolean, default=False)
    remote_trip_number = db.Column(db.Integer, nullable=True)
    notes = db.Column(db.String(500), nullable=True)

    COPY_FIELDS = (
        'date', 'billing_year', 'billing_month', 'entry_type', 'time_start', 'time_end',
        'breaks', 'extra_break_minutes', 'hours_worked', 'hours_billed',
        'vacation_day_number', 'pool_year', 'is_remote', 'remote_trip_number', 'notes',
    )

    @classmethod
    def from_entry(cls, entry):
        return cls(user_id=entry.user_id, **{f: getattr(entry, f) for f in cls.COPY_FIELDS})

    def to_entry(self):
        return WorkEntry(user_id=self.user_id, **{f: getattr(self, f) for f in self.COPY_FIELDS})

    def __repr__(self):
        return f'<TrashEntry {self.date} [{self.entry_type}]>'



class MonthConfig(db.Model):
    __tablename__ = 'month_configs'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    billing_year = db.Column(db.Integer, nullable=False)
    billing_month = db.Column(db.Integer, nullable=False)
    hourly_rate = db.Column(db.Numeric(8, 2), nullable=False, default=0)
    # Wynagrodzenie stałe (miesięczne). Gdy ustawione, stawka godzinowa jest wyliczana
    # automatycznie: wynagrodzenie / wymagane godziny miesiąca. NULL = stawka godzinowa.
    fixed_salary = db.Column(db.Numeric(10, 2), nullable=True)
    expected_hours = db.Column(db.Numeric(6, 2), nullable=True)
    bonus = db.Column(db.Numeric(10, 2), nullable=True, default=0)
    notes = db.Column(db.String(500), nullable=True)

    # Ustawienia okresu rozliczeniowego
    # Domyślnie: od 23. dnia poprzedniego miesiąca do 22. dnia bieżącego
    # Pierwszy dzień okresu rozliczeniowego (1-28); koniec okresu jest wyliczany (patrz periods.py).
    billing_start_day = db.Column(db.Integer, nullable=False, default=1)

    # Zaokrąglanie godzin pracy: 1, 5, 10, 15 lub 30 minut
    round_minutes = db.Column(db.Integer, nullable=False, default=15)

    # Stawka za nadgodziny (% stawki godzinowej), domyślnie 100%
    overtime_rate = db.Column(db.Integer, nullable=False, default=100)

    # Dni robocze jako string CSV z numerami dni tygodnia (0=pon, 6=nie)
    # Domyślnie: pon-pt = '0,1,2,3,4'
    work_days = db.Column(db.String(20), nullable=False, default='0,1,2,3,4')

    # Stawka za pracę w dni poza roboczymi (% stawki godzinowej), domyślnie 100%
    offday_rate = db.Column(db.Integer, nullable=False, default=100)

    # Stawka za dzień chorobowy (% stawki godzinowej). NULL = 100% (jak dzień pracy).
    # Kopiowana z poprzedniego miesiąca przy tworzeniu nowego.
    sick_pay_percent = db.Column(db.Numeric(5, 2), nullable=True)

    # Liczba godzin roboczych w dniu, domyślnie 8
    hours_per_day = db.Column(db.Numeric(4, 2), nullable=False, default=8.00)

    # Dozwolona płatna przerwa w ciągu dnia (minuty), domyślnie 15
    paid_break_minutes = db.Column(db.Integer, nullable=False, default=15)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Potrącenia z wynagrodzenia — kolejność ma znaczenie (potrącenie procentowe liczy się
    # od kwoty pomniejszonej o wszystkie potrącenia znajdujące się wyżej na liście).
    deductions = db.relationship(
        'MonthDeduction', backref='config', cascade='all, delete-orphan',
        order_by='MonthDeduction.position, MonthDeduction.id', lazy='select')

    __table_args__ = (
        db.UniqueConstraint('user_id', 'billing_year', 'billing_month',
                            name='uq_user_billing_period'),
    )

    def work_days_list(self):
        """Zwraca listę dni roboczych jako inty, np. [0, 1, 2, 3, 4]."""
        if not self.work_days:
            return [0, 1, 2, 3, 4]
        try:
            return [int(d.strip()) for d in self.work_days.split(',') if d.strip()]
        except ValueError:
            return [0, 1, 2, 3, 4]

    def copy_deductions_from(self, other):
        """Kopiuje potrącenia z innego miesiąca (nowy miesiąc dziedziczy je po poprzednim)."""
        if other is None:
            return
        for d in other.deductions:
            self.deductions.append(MonthDeduction(
                position=d.position, name=d.name, kind=d.kind, value=d.value))


class MonthDeduction(db.Model):
    """Potrącenie z miesięcznego wynagrodzenia: stałe (kwota) lub procentowe."""
    __tablename__ = 'month_deductions'

    id = db.Column(db.Integer, primary_key=True)
    month_config_id = db.Column(
        db.Integer, db.ForeignKey('month_configs.id', ondelete='CASCADE'),
        nullable=False, index=True)
    position = db.Column(db.Integer, nullable=False, default=0)
    name = db.Column(db.String(100), nullable=False)
    kind = db.Column(db.String(10), nullable=False, default='fixed')   # 'fixed' | 'percent'
    value = db.Column(db.Numeric(10, 2), nullable=False, default=0)


class CompanyHoliday(db.Model):
    """
    Odstępstwo firmy od kalendarza świąt: kind='add' — dodatkowy dzień wolny (name = nazwa),
    kind='skip' — wyłączone święto państwowe (dzień jest zwykłym dniem pracy). Dotyczy
    wszystkich pracowników firmy; jedna data = jeden wiersz.
    """
    __tablename__ = 'company_holidays'

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    date = db.Column(db.Date, nullable=False)
    name = db.Column(db.String(100), nullable=True)
    kind = db.Column(db.String(10), nullable=False, default='add')   # 'add' | 'skip'

    __table_args__ = (
        db.UniqueConstraint('company_id', 'date', name='uq_company_holiday_date'),
    )


class VacationBalance(db.Model):
    __tablename__ = 'vacation_balances'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    year = db.Column(db.Integer, nullable=False)
    # Pula urlopu wypoczynkowego na rok = roczny wymiar + przeniesienie z poprzedniego roku
    vacation_total = db.Column(db.Integer, nullable=False, default=26)
    # Część vacation_total pochodząca z zaległego urlopu poprzedniego roku (wygasa 30 września)
    carry_over = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    on_demand_total = db.Column(db.Integer, nullable=False, default=4)
    remote_total = db.Column(db.Integer, nullable=False, default=0)

    # Osobne, roczne pule urlopowe — nie pomniejszają vacation_total
    care_leave_total = db.Column(db.Integer, nullable=False, default=5)      # Urlop opiekuńczy
    force_majeure_total = db.Column(db.Integer, nullable=False, default=2)   # Siła wyższa
    child_care_total = db.Column(db.Integer, nullable=False, default=2)      # Opieka nad dzieckiem

    __table_args__ = (
        db.UniqueConstraint('user_id', 'year', name='uq_user_year_balance'),
    )


# ---------------------------------------------------------------------------
# Terminale (urządzenia z Chromium uruchamiającym wlogio) przypisane do konta klienta.
# Samo urządzenie nie ma tożsamości w aplikacji — na terminalu loguje się dowolne konto;
# numer służy wyłącznie do ewidencji, który klient ma który terminal.
# Numery nadaje się ręcznie (SQL / Supabase), jedno konto może mieć wiele terminali.
# ---------------------------------------------------------------------------
class Terminal(db.Model):
    __tablename__ = 'terminals'

    id = db.Column(db.Integer, primary_key=True)
    # numer terminala (unikalny w całym systemie), np. 'WL-0001'
    number = db.Column(db.String(32), nullable=False, unique=True, index=True)
    owner_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    note = db.Column(db.String(200), nullable=True)      # np. lokalizacja, uwagi
    assigned_at = db.Column(db.DateTime, default=datetime.utcnow)

    owner = db.relationship('User', foreign_keys=[owner_id],
                            backref=db.backref('terminals', order_by='Terminal.number'))


# ---------------------------------------------------------------------------
# Zespoły kont indywidualnych (widoczne w terminalu pracy)
# ---------------------------------------------------------------------------
TEAM_MAX_MEMBERS = 5


class Team(db.Model):
    __tablename__ = 'teams'

    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    owner = db.relationship('User', foreign_keys=[owner_id])
    members = db.relationship('TeamMember', backref='team', cascade='all, delete-orphan',
                              order_by='TeamMember.id')
    invites = db.relationship('TeamInvite', backref='team', cascade='all, delete-orphan')


class TeamMember(db.Model):
    __tablename__ = 'team_members'

    id = db.Column(db.Integer, primary_key=True)
    team_id = db.Column(db.Integer, db.ForeignKey('teams.id'), nullable=False)
    # unique: jedno konto może być równocześnie tylko w jednym zespole
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, unique=True)
    joined_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User', foreign_keys=[user_id])


class TeamInvite(db.Model):
    __tablename__ = 'team_invites'
    __table_args__ = (db.UniqueConstraint('team_id', 'invitee_id', name='uq_team_invite'),)

    id = db.Column(db.Integer, primary_key=True)
    team_id = db.Column(db.Integer, db.ForeignKey('teams.id'), nullable=False)
    invitee_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    invitee = db.relationship('User', foreign_keys=[invitee_id])
