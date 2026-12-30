from datetime import datetime

import pytest

from app import db, season
from test_admin import login
from test_store import draft, session


def at(monkeypatch, stamp):
    value = datetime.fromisoformat(stamp).replace(tzinfo=season.MOSCOW)
    monkeypatch.setattr(season, 'now', lambda: value)


def test_order_pause_boundaries_and_manual_override(client, monkeypatch):
    at(monkeypatch, '2026-12-31T17:59:59')
    headers = session(client)
    order = draft(client, headers)
    assert db.settings()['orders_open'] == '1'
    at(monkeypatch, '2026-12-31T18:00')
    assert 'Приём заказов приостановлен' in client.get('/mini/max').text
    response = client.post('/api/checkout', headers=headers, json=order)
    assert response.status_code == 400 and 'приостановлен' in response.text
    with db.connect() as c:
        assert not c.execute('SELECT 1 FROM orders').fetchone()
    at(monkeypatch, '2027-01-01T11:59:59')
    with pytest.raises(ValueError, match='приостановлен'):
        db.quote(123, {'method':'pickup'})
    assert db.settings()['manual_open'] == '1'
    at(monkeypatch, '2027-01-01T12:00')
    assert 'Сегодня с 12:00' in client.get('/').text
    assert client.post('/api/checkout', headers=headers, json=order).status_code == 200
    with db.connect(True) as c:
        c.execute("UPDATE settings SET value='0' WHERE key='orders_open'")
    assert db.settings()['orders_open'] == '0'
    assert 'Новогодний график' in client.get('/').text
    at(monkeypatch, '2027-01-02T00:00')
    assert 'Новогодний график' not in client.get('/').text


def test_admin_strip_and_pause_independent(client, monkeypatch):
    at(monkeypatch, '2026-12-31T20:00')
    path = '/admin/settings/schedule'
    token = login(client)
    assert 'Плашка и график' in client.get(path).text
    values = {k: v for k,v in season.DEFAULTS.items() if v != '1'}
    values.update(csrf=token, strip_title='Праздники', strip_text='{график}', pause_enabled='on')
    assert 'сохранены' in client.post(path, data=values).text
    assert 'Праздники' not in client.get('/').text and db.settings()['paused']
    values.pop('pause_enabled')
    values.update(strip_enabled='on', strip_start='', strip_end='', strip_color='#abcdef',
                  strip_link='#catalog', pause_end='2027-01-01T13:30')
    assert 'сохранены' in client.post(path, data=values).text
    for url in ('/', '/mini/telegram', '/mini/max', '/shop-status'):
        html = client.get(url).text
        assert 'Праздники' in html and 'открываемся в 13:30' in html
    assert '#abcdef' in client.get('/banner-styles.css').text
    assert db.settings()['orders_open'] == '1'
    for change in ({'strip_link':'javascript:alert(1)'}, {'pause_end':'2026-12-31T14:30'},
                   {'strip_color':'red;'}, {'strip_start':'2026-13-30T18:00'}):
        assert 'сохранены' not in client.post(path, data={**values, **change}).text
        assert db.settings()['strip_link'] == '#catalog'
