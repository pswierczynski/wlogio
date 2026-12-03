"""
Jednorazowe przypisanie istniejących wpisów do okresów rozliczeniowych wg nowych zasad
(pierwszy dzień okresu + nazwa okresu = miesiąc z większą liczbą dni; patrz wlogio_app/periods.py).

Uruchomienie (PowerShell, z katalogu projektu, z ustawionym DATABASE_URL produkcyjnej bazy):
    python rekey_entries.py            # tryb próbny: tylko raport, nic nie zapisuje
    python rekey_entries.py --apply    # zapisuje zmiany

Kolejność wdrożenia: SQL (krok 1) -> wdrożenie kodu -> ten skrypt -> SQL (krok 2).
"""
import sys

from wlogio_app import create_app, db
from wlogio_app.models import User, WorkEntry
from wlogio_app.routes.entries import rekey_user_entries


def main(apply):
    app = create_app()
    with app.app_context():
        user_ids = [uid for (uid,) in db.session.query(WorkEntry.user_id).distinct().all()]
        total = 0
        for uid in user_ids:
            moved = rekey_user_entries(uid, commit=False)
            if moved:
                user = User.query.get(uid)
                print(f'konto {uid} ({user.email or user.login}): przeniesiono {moved} wpisów')
            total += moved
        if apply:
            db.session.commit()
            print(f'ZAPISANO. Przeniesione wpisy: {total}')
        else:
            db.session.rollback()
            print(f'TRYB PRÓBNY (nic nie zapisano). Do przeniesienia: {total}. Użyj --apply, aby zapisać.')


if __name__ == '__main__':
    main('--apply' in sys.argv)
