def test_app_startuje_i_strona_logowania_dziala(app):
    r = app.test_client().get('/login/')
    assert r.status_code == 200


def test_panel_wymaga_logowania(app):
    r = app.test_client().get('/app/')
    assert r.status_code in (301, 302)
    assert '/login' in r.headers['Location']
