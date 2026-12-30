import hashlib
import hmac
import json
import re
import secrets
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from . import config, db

router = APIRouter()


def checkout_destination(order):
    suffix = '?pay=1' if order['payment_method']=='tbank' and order['payment_status']=='pending' and order['status']!='cancelled' else ''
    return '/order/' + order['public_token'] + suffix


@router.get('/banner-styles.css')
def banner_styles():
    from fastapi.responses import Response
    from .season import foreground
    rules = []
    with db.connect() as c:
        bg = db.settings(c)['strip_color']
        if re.fullmatch(r'#[0-9a-fA-F]{6}', bg):
            rules.append(f".shop-strip{{--strip-bg:{bg};--strip-ink:{foreground(bg)};}}")
        for s in c.execute('SELECT * FROM slides WHERE active=1'):
            colors = [s[k] if re.fullmatch(r'#[a-fA-F0-9]{6}',s[k]) else '#ffffff' for k in ('text_color','button_color','button_text_color')]
            overlay = max(0,min(80,int(s['overlay'])))/100
            if s['layout'] == 'poster':
                accent = s['poster_accent'] if re.fullmatch(r'#[a-fA-F0-9]{6}', s['poster_accent']) else '#ff590e'
                scale = max(65, min(125, int(s['poster_size'])))/100
                rules.append(f"#banner-{int(s['id'])}{{--poster-accent:{accent};--poster-scale:{scale};}}")
            rules.append(f"#banner-{int(s['id'])}{{ --banner-text:{colors[0]}; --banner-button:{colors[1]}; --banner-button-text:{colors[2]}; --banner-shade:{overlay}; }}")
    return Response('\n'.join(rules),media_type='text/css')


def visitor(request):
    if 'visitor' not in request.session:
        # Telegram user IDs are positive. Anonymous web IDs occupy a separate namespace.
        request.session['visitor'] = -secrets.randbelow(2**62) - 1
    return request.session['visitor']


def limit(request, action, maximum):
    key = hashlib.sha256((action + ':' + (request.client.host if request.client else 'unknown')).encode()).hexdigest()
    now = time.time()
    with db.connect(True) as c:
        c.execute('DELETE FROM web_limits WHERE until<?', (now,))
        c.execute('INSERT INTO web_limits VALUES (?,1,?) ON CONFLICT(key) DO UPDATE SET count=count+1', (key, now+600))
        count = c.execute('SELECT count FROM web_limits WHERE key=?', (key,)).fetchone()[0]
    if count > maximum:
        raise HTTPException(429, 'Слишком много запросов. Попробуйте через несколько минут.')


async def payload(request):
    expected = request.session.get('csrf', '')
    if not expected or not hmac.compare_digest(request.headers.get('x-csrf-token', '').encode(), expected.encode()):
        raise HTTPException(403, 'Обновите страницу и повторите действие')
    limit(request, 'cart', 300)
    try:
        value = await request.json()
    except ValueError:
        raise HTTPException(400, 'Некорректный запрос')
    if not isinstance(value, dict):
        raise HTTPException(400, 'Некорректный запрос')
    return value


def cart_state(user):
    items = [dict(p) for p in db.cart(user)]
    return {'items': items, 'subtotal': sum(p['price']*p['quantity'] for p in items),
            'quantity': sum(p['quantity'] for p in items)}


@router.get('/')
@router.get('/mini/{platform}')
def storefront(request: Request, platform: str = ''):
    from .admin import render
    from .integrations import payment_enabled
    if platform:
        if platform not in ('telegram','max'):
            raise HTTPException(404)
        request.session['mini_app'] = platform
    visitor(request)
    from .reporting import capture
    capture(request)
    with db.connect() as c:
        slides = c.execute('SELECT * FROM slides WHERE active=1 ORDER BY position,id').fetchall()
    products = [dict(p) for p in db.products(active=True)]
    from .catalog_labels import unique_labels, label_key
    labels = unique_labels(t for p in products for t in p['tags'].split(','))
    canonical = {label_key(t): t for t in labels}
    for p in products:
        p['tags'] = ', '.join(canonical[label_key(t)] for t in unique_labels(p['tags'].split(',')))
    # Only customer-facing catalog fields cross the public boundary.
    public = [{k: p[k] for k in ('id', 'name', 'description', 'ingredients', 'weight', 'price', 'photo', 'category_id', 'tags', 'allergens', 'nutrition', 'storage')} for p in products]
    from .shop_policy import DISTRICTS
    available_categories = {p['category_id'] for p in products}
    return render(request, 'store.html', products=public, categories=[c for c in db.categories() if c['id'] in available_categories], slides=slides,
                  tags=labels,
                  online=payment_enabled(), districts=DISTRICTS, cart=cart_state(visitor(request)))


@router.get('/shop-status')
def shop_status(request: Request):
    from .admin import render
    return render(request, '_shop_status.html')


@router.get('/assets/{filename}')
def public_media(filename: str):
    if not re.fullmatch(r'[a-f0-9]{32}\.jpg', filename) or Path(filename).name != filename:
        raise HTTPException(404)
    with db.connect() as c:
        allowed = (c.execute('SELECT 1 FROM products WHERE photo=? AND active=1', (filename,)).fetchone()
                   or c.execute('SELECT 1 FROM slides WHERE (photo=? OR mobile_photo=?) AND active=1', (filename,filename)).fetchone()
                   or db.settings(c).get('logo') == filename)
    if not allowed or not (config.MEDIA / filename).is_file():
        raise HTTPException(404)
    return FileResponse(config.MEDIA / filename, media_type='image/jpeg')


@router.get('/api/cart')
def get_cart(request: Request):
    # Do not disclose backend product mappings through the cart endpoint.
    state = cart_state(visitor(request))
    state['items'] = [{k: p[k] for k in ('id', 'name', 'price', 'quantity', 'photo', 'active')} for p in state['items']]
    return state


@router.post('/api/cart')
async def change_cart(request: Request):
    data = await payload(request)
    try:
        pid, delta = data.get('id'), data.get('delta')
        if type(pid) is not int or type(delta) is not int or delta not in (-1, 1, -99):
            raise ValueError('Некорректное количество')
        db.cart_change(visitor(request), pid, delta)
        return get_cart(request)
    except ValueError as exc:
        return JSONResponse({'detail': str(exc)}, 400)


@router.post('/api/quote')
async def quote_cart(request: Request):
    data = await payload(request)
    try:
        user = visitor(request)
        q = db.quote(user, data)
        # An opaque checkout key identifies one purchase, even across retries/network loss.
        key = request.session.setdefault('checkout_key', secrets.token_urlsafe(24))
        return {k: v for k, v in q.items() if k not in ('items','legal_snapshot')} | {'key': key}
    except ValueError as exc:
        return JSONResponse({'detail': str(exc)}, 400)


def contact(data, name, minimum, maximum):
    value = str(data.get(name, '')).strip()
    if not minimum <= len(value) <= maximum:
        label = {'customer':'Имя','phone':'Телефон','address':'Адрес доставки','comment':'Комментарий'}.get(name,name)
        raise ValueError(f'Заполните поле «{label}» ({minimum}–{maximum} символов)')
    return value


@router.post('/api/checkout')
async def checkout(request: Request):
    from .integrations import create_payment, payment_enabled
    data = await payload(request)
    user = visitor(request)
    key = str(data.get('key', ''))
    try:
        # Look up a completed attempt before reading a cart that might already be empty.
        with db.connect() as c:
            old = c.execute('SELECT * FROM orders WHERE token=? AND user_id=?', (key, user)).fetchone()
        if old:
            return {'url': checkout_destination(old)}
        if not key or key != request.session.get('checkout_key'):
            raise ValueError('Обновите итог заказа')
        limit(request, 'checkout', 10)
        customer = contact(data, 'customer', 2, 80)
        phone = re.sub(r'[\s()\-]', '', contact(data, 'phone', 10, 30))
        if re.fullmatch(r'8\d{10}', phone):
            phone = '+7' + phone[1:]
        if not re.fullmatch(r'\+\d{10,15}', phone):
            raise ValueError('Введите телефон с кодом страны, например +79991234567')
        comment = contact(data, 'comment', 0, 500)
        if data.get('consent') is not True:
            raise ValueError('Подтвердите согласие с условиями заказа')
        method = data.get('method')
        payment = data.get('payment', 'cash')
        if (payment not in ('cash', 'card', 'tbank') or (payment == 'tbank' and not payment_enabled())
                or (payment == 'card' and db.settings().get('card_on_receipt') != '1')):
            raise ValueError('Выбранный способ оплаты недоступен')
        address_parts = {}
        if method == 'delivery' and 'address_parts' in data:
            from .delivery_address import normalize, full
            address_parts = normalize(data['address_parts'])
            address = full(address_parts)
        else:
            # Accept older open storefronts and preserve free-form messenger addresses.
            address = contact(data, 'address', 10, 400) if method == 'delivery' else db.settings()['address']
        with db.connect(True) as c:
            # Transaction serializes concurrent duplicate submissions and cart changes.
            old = c.execute('SELECT * FROM orders WHERE token=? AND user_id=?', (key, user)).fetchone()
            if old:
                return {'url': checkout_destination(old)}
            q = db.quote(user, data, c)
            if q['fingerprint'] != data.get('fingerprint'):
                raise ValueError('Цена или корзина изменились. Проверьте новый итог и подтвердите заказ ещё раз.')
            public_token = secrets.token_urlsafe(32)
            oid = c.execute("""INSERT INTO orders(token,user_id,customer,phone,method,address,comment,subtotal,delivery,total,currency,channel,payment_method,payment_status,public_token,consent_at,notified)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,'web',?,?,?,strftime('%Y-%m-%d %H:%M:%S','now'),0)""",
                (key,user,customer,phone,method,address,comment,q['subtotal'],q['delivery'],q['total'],q['currency'],payment,'pending' if payment=='tbank' else 'unpaid',public_token)).lastrowid
            c.execute('UPDATE orders SET discount=?,district=?,legal_snapshot=?,address_parts=? WHERE id=?',
                      (q['discount'],q['district'],q['legal_snapshot'],json.dumps(address_parts,ensure_ascii=False),oid))
            # Source attribution only: it does not authenticate a messenger user.
            from .reporting import record
            record(c, oid, request)
            if request.session.get('mini_app') in ('telegram','max'):
                c.execute('UPDATE orders SET channel=? WHERE id=?',(request.session['mini_app']+'_app',oid))
            c.executemany('INSERT INTO order_items(order_id,name,price,quantity,product_id,iiko_id,iiko_size) VALUES (?,?,?,?,?,?,?)',
                          [(oid,p['name'],p['price'],p['quantity'],p['id'],p['iiko_id'],p['iiko_size']) for p in q['items']])
            if payment == 'tbank':
                create_payment(c, oid)
            else:
                notify_order(c, oid)
            from .customer_accounts import new_order
            new_order(c, oid)
            db.auto_accept(c, oid)
            c.execute('DELETE FROM cart WHERE user_id=?', (user,))
        request.session.pop('checkout_key', None)
        return {'url': '/order/' + public_token + ('?pay=1' if payment=='tbank' else '')}
    except ValueError as exc:
        return JSONResponse({'detail': str(exc)}, 400)


def notify_order(c, oid):
    order = c.execute('SELECT * FROM orders WHERE id=?', (oid,)).fetchone()
    if order['payment_method']=='tbank' and order['payment_status'] not in ('paid','refunded','partial_refund'):
        return
    if order['notified']:
        return
    items = c.execute('SELECT * FROM order_items WHERE order_id=?', (oid,)).fetchall()
    summary = db.order_summary(order, items)
    recipients = db.admin_ids()
    for admin in recipients:
        source = {'telegram':'из Telegram','telegram_app':'из мини-приложения Telegram','max':'из чата MAX','max_app':'из мини-приложения MAX'}.get(order['channel'],'с сайта')
        db.enqueue(c, admin, 'Новый заказ ' + source + '!\n\n' + summary)
    if recipients:
        c.execute('UPDATE orders SET notified=1 WHERE id=?', (oid,))


@router.get('/order/{token}')
def order_result(request: Request, token: str):
    from .admin import render
    with db.connect() as c:
        order = c.execute('SELECT * FROM orders WHERE public_token=?', (token,)).fetchone()
        if not order:
            raise HTTPException(404)
        payment = c.execute('SELECT state,url,error,expires,credentials FROM payments WHERE order_id=?', (order['id'],)).fetchone()
        items = c.execute('SELECT * FROM order_items WHERE order_id=?', (order['id'],)).fetchall()
        subscribed = bool(c.execute('SELECT 1 FROM order_subscriptions WHERE order_id=?',(order['id'],)).fetchone())
    from .order_updates import telegram_state
    from .customer_accounts import links
    ecommerce = None
    if order['user_id'] == request.session.get('visitor'):
        ecommerce = {'id':str(order['id']), 'revenue':order['total']/100,
                     'paid':order['payment_status']=='paid', 'cancelled':order['status']=='cancelled',
                     'purchase':order['status']!='cancelled' and (order['payment_method']!='tbank' or order['payment_status']=='paid'),
                     'currency': 'RUB' if order['currency'] in ('₽','RUB','руб.') else order['currency'],
                     'products':[{'id':str(p['product_id'] or p['id']), 'name':p['name'], 'price':p['price']/100, 'quantity':p['quantity']} for p in items]}
    from .integrations import payment_tracking
    tracking = payment_tracking(order,payment,subscribed)
    payment_terminal = ''
    if tracking['payment_ready']:
        from .vault import unseal
        # The public terminal ID must match this payment, even after switching from demo to live.
        payment_terminal = unseal(payment['credentials']).get('terminal','')
        request.state.bank_payment = bool(payment_terminal)
    waiting = order['payment_method']=='tbank' and order['payment_status'] not in ('paid','refunded','partial_refund')
    return render(request, 'store_order.html', order=order, payment=payment, items=items, awaiting_payment=waiting,
                  auto_pay=waiting and order['status']!='cancelled' and request.query_params.get('pay')=='1',
                  can_start_payment=order['user_id']==request.session.get('visitor'),
                  ecommerce=ecommerce,
                  subscribed=subscribed, telegram=telegram_state(), account_links=links(),
                  tracking=tracking, payment_terminal=payment_terminal)


@router.post('/api/order/{token}/payment')
async def start_payment(request: Request, token: str):
    await payload(request)
    with db.connect() as c:
        order = c.execute('SELECT * FROM orders WHERE public_token=? AND user_id=?',
                          (token,request.session.get('visitor'))).fetchone()
    if not order:
        raise HTTPException(404)
    from .integrations import process_payment, payment_row, log, diagnostic
    row = payment_row(order['id'])
    if row and order['status']!='cancelled' and order['payment_status']=='pending' and row['expires']>time.time():
        try:
            # Claim once, outside the checkout transaction. The worker recovers timeouts.
            await process_payment(order['id'], initialize_only=True)
        except Exception as exc:
            message = diagnostic(exc)
            with db.connect(True) as c:
                c.execute('UPDATE payments SET error=? WHERE order_id=?', (message,order['id']))
            log.warning('Payment initialization order %s: %s', order['id'], type(exc).__name__)
    return JSONResponse({'ok':True}, headers={'Cache-Control':'no-store'})


@router.get('/legal/{page}')
def legal(request: Request, page: str):
    from .admin import render
    from .shop_policy import documents
    if page not in ('privacy', 'offer', 'delivery', 'returns', 'contacts'):
        raise HTTPException(404)
    return render(request, 'legal.html', legal_page=page, legal_text=documents(db.settings())[page])
