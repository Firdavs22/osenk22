from app import db
from test_admin import login


def test_poster_edit_and_visibility(client):
    token = login(client)
    values = dict(csrf=token, id='1', title='Сеты для', poster_line='Компании',
                  poster_kicker='Предложение', poster_highlight='on', poster_price='от 1490 ₽',
                  poster_size='115', poster_accent='#ff5600', layout='poster', text_align='left',
                  show_text='on', show_button='on', active='on', button='Смотреть меню', target='#catalog')
    result = client.post('/admin/slides', data=values)
    assert 'Слайд сохранён' in result.text
    db.init()
    html = client.get('/').text
    assert 'banner-poster' in html and 'poster-line highlight' in html and 'Компании' in html
    assert '1490 ₽' in html and 'Смотреть меню' in html and 'Предложение' in html
    rules = client.get('/banner-styles.css').text
    assert '--poster-scale:1.15' in rules and '--poster-accent:#ff5600' in rules
    assert client.get('/static/fonts/RussoOne-Regular.ttf').status_code == 200
    for invalid in ({'poster_accent':'#abc;'}, {'poster_size':'500'}):
        assert 'Слайд сохранён' not in client.post('/admin/slides', data=values | invalid).text
    del values['show_button'], values['show_text']
    client.post('/admin/slides', data=values)
    html = client.get('/').text
    assert '1490 ₽' not in html and 'poster-cta' not in html and 'poster-title' not in html
    client.post('/admin/slides', data=values | {'layout':'split','show_text':'on'})
    assert 'banner-split' in client.get('/').text
