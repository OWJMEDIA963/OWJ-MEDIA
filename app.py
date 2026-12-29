import os
import base64
import hashlib
import smtplib
from email.message import EmailMessage
import mimetypes
import math
import io
import csv
import json
import uuid
import zipfile
import tempfile
import shutil
import posixpath
import hashlib
import requests
import secrets
import re
import ipaddress
import socket
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from urllib.parse import urlparse
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify, abort, send_file
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from cryptography.fernet import Fernet, InvalidToken
from PIL import Image, ImageOps

app = Flask(__name__, template_folder='.', static_folder='static')
_configured_secret_key = os.environ.get('SECRET_KEY')
if os.environ.get('RENDER', '').lower() == 'true' and not _configured_secret_key:
    raise RuntimeError('Set a strong SECRET_KEY environment variable before production deployment.')
app.config['SECRET_KEY'] = _configured_secret_key or secrets.token_urlsafe(48)
# Primary public domain used for canonical URLs, robots.txt, and sitemap.
app.config['SITE_URL'] = 'https://ynovastore.com'
# Keep users signed in across browser restarts for 30 days. The SECRET_KEY must
# remain unchanged in Render Environment or existing login cookies will be invalidated.
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)
app.config['SESSION_REFRESH_EACH_REQUEST'] = True
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = os.environ.get('RENDER', '').lower() == 'true'
app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get('DATABASE_URL', 'sqlite:///owj_media.db').replace('postgres://', 'postgresql://')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
# Backup archives may contain many product/category images.
app.config['MAX_CONTENT_LENGTH'] = 512 * 1024 * 1024

# Flat GitHub upload layout: serve only the bundled public image assets from the project root.
from flask import send_from_directory
_FLAT_PUBLIC_ASSETS = {'asset_nova-symbol.svg','asset_nova-mark.svg','asset_yn-store-banner.png','asset_yn-store-banner.webp','asset_ynova-mark.svg','asset_ynova-logo.png','asset_ynova-favicon-192.png','asset_ynova-touch-180.png','asset_ynova-favicon-48.png'}
@app.route('/assets/<path:filename>')
def flat_public_asset(filename):
    if filename not in _FLAT_PUBLIC_ASSETS:
        abort(404)
    return send_from_directory(app.root_path, filename)


@app.route('/favicon.ico')
def site_favicon():
    return send_from_directory(app.root_path, 'favicon.ico', mimetype='image/vnd.microsoft.icon')


def _api_cipher():
    raw = hashlib.sha256(app.config['SECRET_KEY'].encode('utf-8')).digest()
    return Fernet(base64.urlsafe_b64encode(raw))

def protect_api_key(value):
    value = (value or '').strip()
    return _api_cipher().encrypt(value.encode()).decode() if value else ''

def reveal_api_key(value):
    value = value or ''
    try:
        return _api_cipher().decrypt(value.encode()).decode()
    except (InvalidToken, ValueError):
        # Backward compatibility for API keys saved before encryption.
        return value

def encrypt_store_secret(value):
    return _api_cipher().encrypt((value or '').encode()).decode()
def decrypt_store_secret(value):
    try: return _api_cipher().decrypt((value or '').encode()).decode()
    except (InvalidToken, ValueError): return value or ''

def format_money(value):
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        number = 0.0
    return f"{number:.2f}".rstrip('0').rstrip('.')


app.jinja_env.filters['money'] = format_money


def format_syp_short(value):
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        number = 0.0
    # Syrian prices are displayed in thousands: 152,000 SYP -> 152.
    short_value = number / 1000.0
    return f"{short_value:,.2f}".rstrip('0').rstrip('.')


app.jinja_env.filters['syp_short'] = format_syp_short


def display_currency_price(value):
    try:
        amount = float(value or 0)
    except (TypeError, ValueError):
        amount = 0.0
    currency = session.get('store_currency', 'USD')
    if currency == 'SYP':
        try:
            rate = float(get_site_setting('syp_per_usd', '0') or 0)
        except (TypeError, ValueError):
            rate = 0
        if rate > 0:
            return f"{format_syp_short(amount * rate)} ل.س"
    return f"${format_money(amount)}"


app.jinja_env.filters['display_price'] = display_currency_price
app.jinja_env.filters['display_balance'] = display_currency_price


def set_site_setting(key, value):
    row = SiteSetting.query.filter_by(key=key).first()
    if row:
        row.value = str(value)
    else:
        db.session.add(SiteSetting(key=key, value=str(value)))
    db.session.commit()
app.jinja_env.filters['local_datetime'] = lambda value: value.replace(tzinfo=timezone.utc).astimezone(ZoneInfo('Europe/Istanbul')).strftime('%Y-%m-%dT%H:%M') if value else ''
app.config['UPLOAD_FOLDER'] = os.path.join(app.root_path, 'static', 'uploads')
ALLOWED_IMAGE_EXTENSIONS = {'png', 'jpg', 'jpeg', 'webp', 'gif'}

def save_deposit_proof_image(field_name):
    """Store a small receipt image inside the database so Render deploys/restarts cannot erase it."""
    file = request.files.get(field_name)
    if not file or not file.filename:
        raise ValueError('ارفق صورة إشعار الحوالة قبل إرسال طلب الشحن.')
    filename = secure_filename(file.filename)
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    mime = {'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'webp': 'image/webp', 'gif': 'image/gif'}.get(ext)
    if not mime:
        raise ValueError('صيغة الصورة غير مدعومة. استخدم PNG أو JPG أو WEBP أو GIF.')
    raw = file.read(1024 * 1024 + 1)
    if not raw:
        raise ValueError('الصورة المرفقة فارغة. اختر صورة صحيحة.')
    if len(raw) > 1024 * 1024:
        raise ValueError('حجم صورة الإشعار يجب ألا يتجاوز 1 ميغابايت.')
    # Basic file signature checks prevent renamed non-image files.
    signatures = {
        'png': raw.startswith(b'\x89PNG\r\n\x1a\n'),
        'jpg': raw.startswith(b'\xff\xd8\xff'), 'jpeg': raw.startswith(b'\xff\xd8\xff'),
        'gif': raw.startswith((b'GIF87a', b'GIF89a')),
        'webp': len(raw) >= 12 and raw[:4] == b'RIFF' and raw[8:12] == b'WEBP'
    }
    if not signatures.get(ext, False):
        raise ValueError('الملف المرفق ليس صورة صالحة من النوع المحدد.')
    return 'data:' + mime + ';base64,' + base64.b64encode(raw).decode('ascii')


def save_uploaded_image(field_name):
    """Save gallery uploads as optimized WebP images suitable for mobile product cards."""
    file = request.files.get(field_name)
    if not file or not file.filename:
        return ''
    original_name = secure_filename(file.filename)
    ext = original_name.rsplit('.', 1)[-1].lower() if '.' in original_name else ''
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        raise ValueError('صيغة الصورة غير مدعومة. استخدم PNG أو JPG أو WEBP أو GIF.')
    raw = file.read(5 * 1024 * 1024 + 1)
    if not raw or len(raw) > 5 * 1024 * 1024:
        raise ValueError('حجم الصورة يجب ألا يتجاوز 5 ميغابايت.')
    os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
    stamp = datetime.utcnow().strftime('%Y%m%d%H%M%S%f')
    # Preserve animated GIFs; convert ordinary photos/graphics to compressed WebP.
    if ext == 'gif':
        filename = f'{stamp}_{original_name}'
        with open(os.path.join(app.config['UPLOAD_FOLDER'], filename), 'wb') as output:
            output.write(raw)
    else:
        try:
            image = Image.open(io.BytesIO(raw))
            image = ImageOps.exif_transpose(image)
            if image.mode not in ('RGB', 'RGBA'):
                image = image.convert('RGBA' if 'transparency' in image.info else 'RGB')
            image.thumbnail((1200, 1200), Image.Resampling.LANCZOS)
            if image.mode == 'RGBA':
                # WebP supports alpha transparency.
                pass
            quality = 86
            buffer = io.BytesIO()
            image.save(buffer, format='WEBP', quality=quality, method=6)
            while buffer.tell() > 200 * 1024 and quality > 48:
                quality -= 6
                buffer = io.BytesIO()
                image.save(buffer, format='WEBP', quality=quality, method=6)
            while buffer.tell() > 200 * 1024 and max(image.size) > 640:
                new_size = (max(1, int(image.width * .85)), max(1, int(image.height * .85)))
                image = image.resize(new_size, Image.Resampling.LANCZOS)
                buffer = io.BytesIO()
                image.save(buffer, format='WEBP', quality=max(45, quality), method=6)
            filename = f'{stamp}_{os.path.splitext(original_name)[0]}.webp'
            with open(os.path.join(app.config['UPLOAD_FOLDER'], filename), 'wb') as output:
                output.write(buffer.getvalue())
        except Exception as exc:
            raise ValueError('تعذّر قراءة الصورة. اختر صورة JPG أو PNG أو WEBP صالحة من الاستديو.') from exc
    return '/static/uploads/' + filename


def save_campaign_banner_image(field_name):
    file = request.files.get(field_name)
    if not file or not file.filename:
        return ''
    filename = secure_filename(file.filename)
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    if ext not in {'png', 'jpg', 'jpeg', 'webp', 'gif'}:
        raise ValueError('صيغة صورة البانر غير مدعومة.')
    raw = file.read(5 * 1024 * 1024 + 1)
    if not raw or len(raw) > 5 * 1024 * 1024:
        raise ValueError('حجم صورة البانر يجب ألا يتجاوز 5 ميغابايت.')
    valid = (ext == 'png' and raw.startswith(b'\x89PNG\r\n\x1a\n')) or (ext in ('jpg','jpeg') and raw.startswith(b'\xff\xd8\xff')) or (ext == 'gif' and raw.startswith((b'GIF87a',b'GIF89a'))) or (ext == 'webp' and len(raw) >= 12 and raw[:4] == b'RIFF' and raw[8:12] == b'WEBP')
    if not valid:
        raise ValueError('ملف البانر ليس صورة صالحة.')
    os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
    filename = f"campaign_{datetime.utcnow().strftime('%Y%m%d%H%M%S%f')}_{filename}"
    with open(os.path.join(app.config['UPLOAD_FOLDER'], filename), 'wb') as output:
        output.write(raw)
    return '/static/uploads/' + filename

db = SQLAlchemy(app)

class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    full_name = db.Column(db.String(120), default='')
    email = db.Column(db.String(160), default='')
    phone = db.Column(db.String(40), default='')
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), default='user')
    balance_usd = db.Column(db.Float, default=0.0)
    loyalty_points = db.Column(db.Integer, default=0, nullable=False)
    referral_code = db.Column(db.String(20), unique=True, index=True, default='')
    referred_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True, index=True)
    referral_rewarded = db.Column(db.Boolean, default=False, nullable=False)
    is_verified = db.Column(db.Boolean, default=False)
    is_trusted_merchant = db.Column(db.Boolean, default=False)
    merchant_tier = db.Column(db.String(20), default='merchant', nullable=False)  # merchant or wholesale
    is_banned = db.Column(db.Boolean, default=False)
    # Firebase identity is additive; legacy username/password accounts remain unchanged.
    firebase_uid = db.Column(db.String(128), nullable=True)
    ban_reason = db.Column(db.String(500), default='')
    ban_appeal = db.Column(db.Text, default='')
    appeal_status = db.Column(db.String(30), default='')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    @property
    def is_authenticated(self): return True
    def set_password(self, password): self.password_hash = generate_password_hash(password)
    def check_password(self, password): return check_password_hash(self.password_hash, password)


class SiteLock(db.Model):
    __tablename__ = 'site_lock'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, unique=True, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    user = db.relationship('User')


class DigitalAccountProduct(db.Model):
    __tablename__ = 'digital_account_product'
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(180), nullable=False)
    game = db.Column(db.String(100), default='')
    platform = db.Column(db.String(40), default='other')
    account_email = db.Column(db.String(240), nullable=False)
    encrypted_password = db.Column(db.Text, nullable=False)
    account_username = db.Column(db.String(240), default='')
    encrypted_username_password = db.Column(db.Text, default='')
    account_id = db.Column(db.String(160), default='')
    image_url = db.Column(db.String(500), default='')
    price = db.Column(db.Float, default=0.0)
    description = db.Column(db.Text, default='')
    is_available = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class DigitalAccountPurchase(db.Model):
    __tablename__ = 'digital_account_purchase'
    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey('digital_account_product.id'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    price_paid = db.Column(db.Float, default=0.0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    product = db.relationship('DigitalAccountProduct')
    user = db.relationship('User')


class MerchantApplication(db.Model):
    id=db.Column(db.Integer,primary_key=True)
    user_id=db.Column(db.Integer,db.ForeignKey('user.id'),nullable=False)
    details=db.Column(db.Text,default='')
    facebook_url=db.Column(db.String(500),default='')
    instagram_url=db.Column(db.String(500),default='')
    real_name=db.Column(db.String(180),default='')
    social_url=db.Column(db.String(500),default='')
    contact_phone=db.Column(db.String(40),default='')
    status=db.Column(db.String(20),default='pending')
    weekly_bonus=db.Column(db.Float,default=0.0)
    last_bonus_at=db.Column(db.DateTime,default=None)
    national_id_encrypted=db.Column(db.Text,default='')
    document_path=db.Column(db.String(500),default='')
    document_mime=db.Column(db.String(80),default='')
    verification_status=db.Column(db.String(30),default='not_checked')
    verification_result=db.Column(db.Text,default='')
    verified_at=db.Column(db.DateTime,default=None)
    created_at=db.Column(db.DateTime,default=datetime.utcnow)
    user=db.relationship('User')

class SocialLink(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    platform = db.Column(db.String(30), unique=True, nullable=False)
    url = db.Column(db.String(500), default='')
    username = db.Column(db.String(120), default='')


class ApiApplication(db.Model):
    id=db.Column(db.Integer,primary_key=True)
    user_id=db.Column(db.Integer,db.ForeignKey('user.id'),nullable=False)
    website_url=db.Column(db.String(500),default='')
    details=db.Column(db.Text,default='')
    status=db.Column(db.String(20),default='pending')
    encrypted_key=db.Column(db.Text,default='')
    created_at=db.Column(db.DateTime,default=datetime.utcnow)
    user=db.relationship('User')

class Category(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    image_url = db.Column(db.String(500), default='')
    parent_id = db.Column(db.Integer, db.ForeignKey('category.id'), nullable=True)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    description = db.Column(db.Text, default='')
    parent = db.relationship('Category', remote_side=[id], backref=db.backref('subcategories', lazy=True))

class Service(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False)
    category_id = db.Column(db.Integer, db.ForeignKey('category.id'), nullable=False)
    price = db.Column(db.Float, default=1.0) # price per 1000 for SMM, fixed price for manual
    price_per_1000 = db.Column(db.Float, default=1.0)
    merchant_price = db.Column(db.Float, default=0.0)  # standard merchant price; 0 means use public price
    wholesale_price = db.Column(db.Float, default=0.0)  # wholesale merchant price; 0 means use public price
    discount_percent = db.Column(db.Float, default=0.0)
    discount_active = db.Column(db.Boolean, default=False)
    min_quantity = db.Column(db.Integer, default=10)
    max_quantity = db.Column(db.Integer, default=10000)
    input_label = db.Column(db.String(180), default='الرابط أو الآيدي')
    order_fields = db.Column(db.Text, default='[]')
    service_type = db.Column(db.String(20), default='manual')
    api_provider_id = db.Column(db.Integer, db.ForeignKey('smm_provider.id'), nullable=True)
    api_service_id = db.Column(db.String(80), default='')
    requires_customer_input = db.Column(db.Boolean, default=True, nullable=False)
    image_url = db.Column(db.String(500), default='')
    description = db.Column(db.Text, default='')
    extra_details = db.Column(db.Text, default='')
    start_time = db.Column(db.String(180), default='')
    is_available = db.Column(db.Boolean, default=True)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    category = db.relationship('Category', backref=db.backref('services', lazy=True))

class SMMProvider(db.Model):
    __tablename__ = 'smm_provider'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    api_url = db.Column(db.String(500), nullable=False)
    api_key = db.Column(db.Text, nullable=False)  # encrypted live key (legacy field)
    test_api_key = db.Column(db.Text, default='')
    live_api_key = db.Column(db.Text, default='')
    api_protocol = db.Column(db.String(30), default='legacy')  # legacy, syria_market, alwan_store, samacard, gh_store
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class SMMCatalogService(db.Model):
    __tablename__ = 'smm_catalog_service'
    id = db.Column(db.Integer, primary_key=True)
    provider_id = db.Column(db.Integer, db.ForeignKey('smm_provider.id'), nullable=False, index=True)
    service_code = db.Column(db.String(80), nullable=False)
    name = db.Column(db.String(240), default='')
    category_name = db.Column(db.String(160), default='')
    rate = db.Column(db.Float, default=0)
    min_quantity = db.Column(db.Integer, default=1)
    max_quantity = db.Column(db.Integer, default=10000)
    package_json = db.Column(db.Text, default='{}')  # GH Store package fields and metadata
    display_name_ar = db.Column(db.String(240), default='')  # admin Arabic display override
    provider = db.relationship('SMMProvider', backref=db.backref('catalog_services', cascade='all, delete-orphan'))

class Coupon(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(40), unique=True, nullable=False, index=True)
    discount_percent = db.Column(db.Float, default=0.0)
    discount_fixed = db.Column(db.Float, default=0.0)
    max_uses = db.Column(db.Integer, default=0)  # 0 = unlimited
    used_count = db.Column(db.Integer, default=0)
    expires_at = db.Column(db.DateTime, nullable=True)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class CouponMerchantAccess(db.Model):
    __tablename__ = 'coupon_merchant_access'
    id = db.Column(db.Integer, primary_key=True)
    coupon_id = db.Column(db.Integer, db.ForeignKey('coupon.id'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    __table_args__ = (db.UniqueConstraint('coupon_id', 'user_id', name='uq_coupon_merchant_access'),)

class CouponServiceAccess(db.Model):
    __tablename__ = 'coupon_service_access'
    id = db.Column(db.Integer, primary_key=True)
    coupon_id = db.Column(db.Integer, db.ForeignKey('coupon.id'), nullable=False, index=True)
    service_id = db.Column(db.Integer, db.ForeignKey('service.id'), nullable=False, index=True)
    final_price = db.Column(db.Float, nullable=True)  # merchant coupon's manually selected final price
    __table_args__ = (db.UniqueConstraint('coupon_id', 'service_id', name='uq_coupon_service_access'),)

class CouponUse(db.Model):
    __table_args__ = (db.UniqueConstraint('coupon_id', 'user_id', name='uq_coupon_use_per_user'),)
    id = db.Column(db.Integer, primary_key=True)
    coupon_id = db.Column(db.Integer, db.ForeignKey('coupon.id'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    order_id = db.Column(db.Integer, db.ForeignKey('order.id'), nullable=False)
    discount = db.Column(db.Float, default=0.0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    coupon = db.relationship('Coupon')
    user = db.relationship('User')

class ServiceReview(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey('order.id'), unique=True, nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    rating = db.Column(db.Integer, nullable=False)
    comment = db.Column(db.String(500), default='')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    order = db.relationship('Order', backref=db.backref('review', uselist=False))
    user = db.relationship('User')

class Order(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    service_id = db.Column(db.Integer, db.ForeignKey('service.id'), nullable=True)
    service_name = db.Column(db.String(160), default='')
    link = db.Column(db.String(1000), default='')
    quantity = db.Column(db.Integer, default=1)
    total_price = db.Column(db.Float, default=0.0)
    status = db.Column(db.String(40), default='قيد المراجعة')
    provider_order_id = db.Column(db.String(120), default='', index=True)
    # SamaCard idempotency/reference UUID, stored separately from provider's returned order_id.
    provider_order_uuid = db.Column(db.String(36), default='', index=True)
    # Additive order controls: prevent API polling from undoing admin decisions and make refunds idempotent.
    admin_status_override = db.Column(db.Boolean, default=False, nullable=False)
    refunded = db.Column(db.Boolean, default=False, nullable=False)
    loyalty_awarded = db.Column(db.Boolean, default=False, nullable=False)
    delivery_details = db.Column(db.Text, default='')
    status_note = db.Column(db.Text, default='')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    user = db.relationship('User', backref='orders')
    service = db.relationship('Service')

class VerificationRequest(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    full_name = db.Column(db.String(120), default='')
    email = db.Column(db.String(160), default='')
    phone = db.Column(db.String(40), default='')
    gender = db.Column(db.String(30), default='')
    age = db.Column(db.Integer, default=0)
    rejection_reason = db.Column(db.String(500), default='')
    status = db.Column(db.String(20), default='pending')
    user = db.relationship('User')

class Agent(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    city = db.Column(db.String(120), default='')
    phone = db.Column(db.String(60), default='')
    details = db.Column(db.Text, default='')


class StorePartner(db.Model):
    __tablename__ = 'store_partner'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False)
    logo_url = db.Column(db.String(500), default='')
    phone = db.Column(db.String(60), default='')
    contact_url = db.Column(db.String(500), default='')
    description = db.Column(db.String(500), default='')
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

class PaymentMethod(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    qr_code_url = db.Column(db.String(500), default='')
    account_number = db.Column(db.String(180), default='')
    instructions = db.Column(db.Text, default='')

class SMSNumberProvider(db.Model):
    __tablename__ = 'sms_number_provider'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    api_url = db.Column(db.String(500), nullable=False)
    api_key = db.Column(db.Text, nullable=False)
    protocol = db.Column(db.String(40), default='generic')
    notes = db.Column(db.Text, default='')
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class DepositRequest(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    amount = db.Column(db.Float, default=0)
    proof = db.Column(db.String(500), default='')
    proof_image = db.Column(db.Text, default='')
    status = db.Column(db.String(30), default='قيد المراجعة')
    rejection_reason = db.Column(db.String(500), default='')
    payment_method_name = db.Column(db.String(120), default='')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    user = db.relationship('User')


class SupportTicket(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    subject = db.Column(db.String(160), nullable=False, default='استفسار دعم')
    status = db.Column(db.String(30), nullable=False, default='مفتوحة')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    user = db.relationship('User', backref=db.backref('support_tickets', lazy=True))
    messages = db.relationship('SupportMessage', backref='ticket', lazy=True, cascade='all, delete-orphan', order_by='SupportMessage.created_at')


class SupportMessage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    ticket_id = db.Column(db.Integer, db.ForeignKey('support_ticket.id'), nullable=False)
    sender_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    sender_role = db.Column(db.String(20), nullable=False, default='user')
    content = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    sender = db.relationship('User')


class WalletTransaction(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    admin_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    transaction_type = db.Column(db.String(30), nullable=False, default='withdrawal')
    amount = db.Column(db.Float, nullable=False)
    reason = db.Column(db.String(500), nullable=False, default='')
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    user = db.relationship('User', foreign_keys=[user_id])
    admin = db.relationship('User', foreign_keys=[admin_id])


class Notification(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    title = db.Column(db.String(160), nullable=False)
    message = db.Column(db.String(500), nullable=False)
    url = db.Column(db.String(500), default='/notifications')
    is_read = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    user = db.relationship('User', backref=db.backref('notifications', lazy=True, cascade='all, delete-orphan'))


class PushSubscription(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    endpoint = db.Column(db.Text, unique=True, nullable=False)
    p256dh = db.Column(db.String(255), nullable=False)
    auth = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    user = db.relationship('User', backref=db.backref('push_subscriptions', lazy=True, cascade='all, delete-orphan'))


class StoreCampaign(db.Model):
    __tablename__ = 'store_campaign'
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(180), nullable=False, default='')
    message = db.Column(db.String(500), default='')
    banner_text = db.Column(db.String(240), default='')
    background_color = db.Column(db.String(20), default='#101b35')
    text_color = db.Column(db.String(20), default='#ffffff')
    accent_color = db.Column(db.String(20), default='#f5c542')
    image_url = db.Column(db.String(500), default='')
    animation = db.Column(db.String(30), default='glow')
    layout_style = db.Column(db.String(30), default='event')
    discount_percent = db.Column(db.Float, default=0.0)
    audience = db.Column(db.String(20), default='all')  # all, merchants, customers
    product_ids = db.Column(db.Text, default='[]')      # empty list means all products
    starts_at = db.Column(db.DateTime, nullable=True)
    ends_at = db.Column(db.DateTime, nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class SiteSetting(db.Model):
    __tablename__ = 'site_setting'
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(100), unique=True, nullable=False, index=True)
    value = db.Column(db.String(500), nullable=False, default='')


def get_site_setting(key, default=''):
    try:
        row = SiteSetting.query.filter_by(key=key).first()
        return row.value if row and row.value is not None else default
    except Exception:
        return default


class AIAssistantConfig(db.Model):
    __tablename__ = 'ai_assistant_config'
    id = db.Column(db.Integer, primary_key=True)
    provider = db.Column(db.String(30), nullable=False, default='openai')  # openai or gemini
    api_url = db.Column(db.String(500), nullable=False, default='https://api.openai.com/v1/chat/completions')
    model = db.Column(db.String(160), nullable=False, default='gpt-4o-mini')
    encrypted_api_key = db.Column(db.Text, nullable=False, default='')
    instructions = db.Column(db.Text, nullable=False, default='')
    is_enabled = db.Column(db.Boolean, nullable=False, default=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class MerchantVerificationConfig(db.Model):
    __tablename__ = 'merchant_verification_config'
    id = db.Column(db.Integer, primary_key=True)
    encrypted_api_key = db.Column(db.Text, nullable=False, default='')
    model = db.Column(db.String(120), nullable=False, default='gemini-2.5-flash')
    is_enabled = db.Column(db.Boolean, nullable=False, default=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class SocialRewardRequest(db.Model):
    __tablename__ = 'social_reward_request'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    proof = db.Column(db.Text, nullable=False, default='')
    status = db.Column(db.String(20), nullable=False, default='pending')
    admin_note = db.Column(db.String(500), default='')
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    reviewed_at = db.Column(db.DateTime)
    user = db.relationship('User')


def send_user_notification(user_id, title, message, url='/notifications'):
    # Save an in-site notification; send phone/browser push when VAPID is configured.
    db.session.add(Notification(user_id=user_id, title=title[:160], message=message[:500], url=url[:500]))
    db.session.flush()
    public_key = os.environ.get('VAPID_PUBLIC_KEY', '').strip()
    private_key = os.environ.get('VAPID_PRIVATE_KEY', '').strip()
    subject = os.environ.get('VAPID_SUBJECT', 'mailto:admin@example.com').strip()
    if public_key and private_key:
        try:
            from pywebpush import webpush
            import json
            for sub in PushSubscription.query.filter_by(user_id=user_id).all():
                try:
                    webpush(subscription_info={'endpoint': sub.endpoint, 'keys': {'p256dh': sub.p256dh, 'auth': sub.auth}}, data=json.dumps({'title': title, 'body': message, 'url': url}), vapid_private_key=private_key, vapid_claims={'sub': subject})
                except Exception as exc:
                    status = getattr(getattr(exc, 'response', None), 'status_code', None)
                    if status in (404, 410):
                        db.session.delete(sub)
        except ImportError:
            app.logger.warning('pywebpush is not installed; saved in-app notification only')
        except Exception:
            app.logger.exception('Unable to send push notification')


def send_admin_email_notification(title, message, url='/admin'):
    """Send admin event alerts by email when SMTP environment settings are configured."""
    recipient = os.environ.get('ADMIN_NOTIFICATION_EMAIL', 'yagha191@gmail.com').strip()
    smtp_host = os.environ.get('SMTP_HOST', 'smtp.gmail.com').strip()
    smtp_port = int(os.environ.get('SMTP_PORT', '587'))
    smtp_username = os.environ.get('SMTP_USERNAME', '').strip()
    smtp_password = os.environ.get('SMTP_PASSWORD', '').strip()
    from_email = os.environ.get('SMTP_FROM_EMAIL', smtp_username).strip()
    if not (recipient and smtp_username and smtp_password and from_email):
        app.logger.info('Admin email alerts are not configured; skipping email notification.')
        return False
    try:
        msg = EmailMessage()
        msg['Subject'] = f'YNOVA STORE | {title}'
        msg['From'] = from_email
        msg['To'] = recipient
        msg.set_content(f'{title}\n\n{message}\n\nرابط لوحة الإدارة: {os.environ.get("SITE_URL", "").rstrip("/")}{url}')
        with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(smtp_username, smtp_password)
            server.send_message(msg)
        return True
    except Exception:
        app.logger.exception('Unable to send admin email notification')
        return False


def notify_admins(title, message, url='/admin'):
    """Send in-site, phone push, and configured email notifications to administrators."""
    for admin_user in User.query.filter_by(role='admin').all():
        send_user_notification(admin_user.id, title, message, url)
    send_admin_email_notification(title, message, url)



def notify_provider_outage(provider, title, message, cooldown_minutes=15):
    """Notify admins of API outages, with a per-provider cooldown."""
    provider_id = (provider if isinstance(provider, int) else (getattr(provider, 'id', None) or 0))
    key = f'provider_alert_last_{provider_id}'
    row = SiteSetting.query.filter_by(key=key).first()
    now = datetime.utcnow()
    if row:
        try:
            last = datetime.fromisoformat(row.value)
            if now - last < timedelta(minutes=cooldown_minutes):
                return False
        except Exception:
            pass
        row.value = now.isoformat()
    else:
        db.session.add(SiteSetting(key=key, value=now.isoformat()))
    notify_admins(title, message, url_for('admin_orders_page'))
    db.session.commit()
    return True


def get_or_create_single_support_ticket(user_id):
    # Merge legacy tickets into one ongoing customer-service conversation.
    tickets = SupportTicket.query.filter_by(user_id=user_id).order_by(SupportTicket.updated_at.desc(), SupportTicket.id.desc()).all()
    if not tickets:
        ticket = SupportTicket(user_id=user_id, subject='محادثة خدمة العملاء')
        db.session.add(ticket)
        db.session.flush()
        return ticket
    primary = tickets[0]
    primary.subject = 'محادثة خدمة العملاء'
    for old in tickets[1:]:
        for msg in old.messages:
            msg.ticket = primary
        db.session.delete(old)
    return primary

def active_campaign_for(user=None, service=None):
    now = datetime.utcnow()
    rows = StoreCampaign.query.filter_by(is_active=True).order_by(StoreCampaign.id.desc()).all()
    for campaign in rows:
        if campaign.starts_at and campaign.starts_at > now:
            continue
        if campaign.ends_at and campaign.ends_at <= now:
            continue
        if campaign.audience == 'merchants' and not (user and user.is_trusted_merchant):
            continue
        if campaign.audience == 'customers' and (user and user.is_trusted_merchant):
            continue
        if service is not None:
            try:
                selected_ids = [int(x) for x in json.loads(campaign.product_ids or '[]')]
            except Exception:
                selected_ids = []
            if selected_ids and service.id not in selected_ids:
                continue
        return campaign
    return None


def campaign_discount_for(user, service=None):
    campaign = active_campaign_for(user, service)
    if not campaign or not campaign.discount_percent:
        return 0.0
    try:
        ids = json.loads(campaign.product_ids or '[]')
        ids = [int(x) for x in ids]
    except Exception:
        ids = []
    if ids and (not service or service.id not in ids):
        return 0.0
    return max(0.0, min(100.0, float(campaign.discount_percent or 0)))


def campaign_price(base, user, service=None):
    discount = campaign_discount_for(user, service)
    base = max(0.0, float(base or 0))
    return base * (1.0 - discount / 100.0), discount


def service_price_for(user, service, quantity_rate=False):
    """Return the configured price for the user's merchant tier; zero falls back to public."""
    public_price = (service.price_per_1000 or service.price or 0) if quantity_rate else (service.price or 0)
    if not user or not getattr(user, 'is_trusted_merchant', False):
        return public_price
    if getattr(user, 'merchant_tier', 'merchant') == 'wholesale':
        tier_price = getattr(service, 'wholesale_price', 0) or 0
    else:
        tier_price = getattr(service, 'merchant_price', 0) or 0
    return tier_price if tier_price > 0 else public_price


@app.context_processor
def inject_globals():
    user = db.session.get(User, session.get('user_id')) if session.get('user_id') else None
    unread_count = Notification.query.filter_by(user_id=user.id, is_read=False).count() if user else 0
    try:
        currency_rate = float(get_site_setting('syp_per_usd', '0') or 0)
    except (TypeError, ValueError):
        currency_rate = 0.0
    store_currency = session.get('store_currency', 'USD')
    if store_currency == 'SYP' and currency_rate <= 0:
        store_currency = 'USD'
        session['store_currency'] = 'USD'
    return {'current_user': user, 'site_name': 'YNOVA STORE', 'unread_notification_count': unread_count, 'site_default_theme': get_site_setting('default_theme', 'dark'), 'active_store_campaign': active_campaign_for(user), 'campaign_discount_for': lambda service: campaign_discount_for(user, service), 'service_price_for': service_price_for, 'store_currency': store_currency, 'currency_rate': currency_rate}

def login_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not session.get('user_id'):
            flash('سجّل الدخول أو أنشئ حساباً أولاً لإرسال الطلب.', 'error')
            if request.method == 'POST' and request.endpoint == 'place_order':
                try:
                    session['pending_order'] = {
                        'service_id': int(kwargs.get('service_id')),
                        'link': (request.form.get('link') or '')[:1000],
                        'quantity': (request.form.get('quantity') or '')[:20],
                        'coupon_code': (request.form.get('coupon_code') or '')[:40],
                        'custom_fields': {k: (v or '')[:500] for k, v in request.form.items() if k.startswith('order_field_')}
                    }
                except (TypeError, ValueError):
                    session.pop('pending_order', None)
            target = request.full_path.rstrip('?') if request.method == 'GET' else ''
            if request.referrer:
                ref = urlparse(request.referrer)
                if not ref.netloc or ref.netloc == request.host:
                    target = (ref.path or '/') + (('?' + ref.query) if ref.query else '')
            if not target or not target.startswith('/') or target.startswith('//'):
                target = url_for('index')
            return redirect(url_for('login', next=target))
        user = db.session.get(User, session.get('user_id'))
        if not user:
            session.clear()
            return redirect(url_for('login'))
        if user.is_banned:
            session.clear()
            return redirect(url_for('banned_account', user_id=user.id))
        return fn(*args, **kwargs)
    return wrapped

def admin_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        user = db.session.get(User, session.get('user_id')) if session.get('user_id') else None
        if not user or user.role != 'admin': abort(403)
        return fn(*args, **kwargs)
    return wrapped

def employee_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        user = db.session.get(User, session.get('user_id')) if session.get('user_id') else None
        if not user or user.role not in ('admin', 'employee'):
            abort(403)
        return fn(*args, **kwargs)
    return wrapped


def ensure_referral_code(user):
    if not user.referral_code:
        alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
        while True:
            code = ''.join(__import__('secrets').choice(alphabet) for _ in range(8))
            if not User.query.filter_by(referral_code=code).first():
                user.referral_code = code
                break
    return user.referral_code

def award_completed_order_points(order):
    if order.loyalty_awarded or order.refunded or order.status != 'مكتمل':
        return 0
    buyer = db.session.get(User, order.user_id)
    if not buyer:
        return 0
    buyer.loyalty_points = (buyer.loyalty_points or 0) + 3
    order.loyalty_awarded = True
    send_user_notification(buyer.id, 'نقاط ولاء جديدة', f'كسبت 3 نقاط بعد اكتمال طلبك #{order.id}.', '/profile')
    if buyer.referred_by_id and not buyer.referral_rewarded:
        inviter = db.session.get(User, buyer.referred_by_id)
        if inviter:
            inviter.loyalty_points = (inviter.loyalty_points or 0) + 40
            buyer.referral_rewarded = True
            send_user_notification(inviter.id, 'مكافأة دعوة صديق', f'حصلت على 40 نقطة لأن صديقك @{buyer.username} اشترى أول خدمة.', '/profile')
            send_user_notification(buyer.id, 'تم تفعيل دعوة الصديق', 'تم احتساب عملية الشراء الأولى ضمن برنامج دعوة الأصدقاء.', '/profile')
    return 3

def current_user():
    return db.session.get(User, session.get('user_id')) if session.get('user_id') else None


def process_weekly_merchant_bonus(user):
    """Credit an approved merchant's weekly bonus at most once per 7 days."""
    application = (MerchantApplication.query
                   .filter_by(user_id=user.id, status='approved')
                   .order_by(MerchantApplication.id.desc())
                   .first())
    if not application:
        return
    try:
        bonus = max(0.0, float(application.weekly_bonus or 0))
    except (TypeError, ValueError):
        app.logger.exception('Invalid weekly merchant bonus for user %s', user.id)
        return
    if bonus <= 0:
        return
    now = datetime.utcnow()
    # Older approved requests may not have a timestamp; start their first cycle now.
    if not application.last_bonus_at:
        application.last_bonus_at = now
        db.session.commit()
        return
    if now - application.last_bonus_at >= timedelta(days=7):
        user.balance_usd = float(user.balance_usd or 0) + bonus
        application.last_bonus_at = now
        db.session.commit()

@app.before_request
def enforce_account_ban():
    user_id = session.get('user_id')
    if not user_id:
        return None
    user = db.session.get(User, user_id)
    if user and user.is_trusted_merchant and not user.is_banned and request.endpoint not in {'static'}:
        process_weekly_merchant_bonus(user)
    if user and user.is_banned and request.endpoint not in {'banned_account', 'submit_ban_appeal', 'logout', 'static'}:
        session.clear()
        return redirect(url_for('banned_account', user_id=user.id))
    # Optional per-account site lock. All pages stay inaccessible until unlocked.
    if user and request.endpoint not in {'static', 'site_lock', 'site_lock_unlock', 'logout'}:
        lock = SiteLock.query.filter_by(user_id=user.id).first()
        if lock and session.get('site_unlocked_user_id') != user.id:
            return redirect(url_for('site_lock'))
    return None


@app.before_request
def enforce_global_maintenance():
    """During maintenance, keep administrators and static assets available; block all visitor traffic."""
    if request.endpoint in {'static', 'flat_public_asset', 'site_favicon', 'site_lock', 'site_lock_unlock', 'recover_site_lock', 'login', 'google_auth', 'google_auth_complete'}:
        return None
    if get_site_setting('maintenance_mode', '0') != '1':
        return None
    user = db.session.get(User, session.get('user_id')) if session.get('user_id') else None
    if user and user.role == 'admin':
        return None
    # Allow the maintenance page itself; all other requests (including POST mutations) are blocked.
    if request.endpoint == 'maintenance_page':
        return None
    return render_template('page_maintenance.html'), 503


@app.route('/maintenance')
def maintenance_page():
    if get_site_setting('maintenance_mode', '0') != '1':
        return redirect(url_for('index'))
    return render_template('page_maintenance.html'), 503


@app.route('/admin/maintenance')
@admin_required
def admin_maintenance_page():
    return render_template('page_admin_maintenance.html', maintenance_enabled=(get_site_setting('maintenance_mode', '0') == '1'))


@app.route('/admin/maintenance/toggle', methods=['POST'])
@admin_required
def toggle_global_maintenance():
    enabled = request.form.get('enabled') == '1'
    row = SiteSetting.query.filter_by(key='maintenance_mode').first()
    if row is None:
        row = SiteSetting(key='maintenance_mode', value='1' if enabled else '0')
        db.session.add(row)
    else:
        row.value = '1' if enabled else '0'
    db.session.commit()
    flash('تم تفعيل وضع الصيانة. لوحة الإدارة والنسخ الاحتياطي ما زالا متاحين.' if enabled else 'تم إيقاف وضع الصيانة وعودة المتجر للعمل.', 'success')
    return redirect(url_for('admin_maintenance_page'))


@app.route('/admin/featured_products', methods=['POST'])
@admin_required
def save_featured_products():
    ids = []
    for raw in request.form.getlist('featured_service_ids'):
        try:
            sid = int(raw)
        except (TypeError, ValueError):
            continue
        if Service.query.filter_by(id=sid, is_available=True).first() and sid not in ids:
            ids.append(sid)
    row = SiteSetting.query.filter_by(key='featured_service_ids').first()
    value = json.dumps(ids)
    if row is None:
        db.session.add(SiteSetting(key='featured_service_ids', value=value))
    else:
        row.value = value
    db.session.commit()
    flash('تم حفظ المنتجات الأكثر طلباً في الشريط المتحرك.', 'success')
    return redirect(url_for('admin'))


@app.route('/store/accounts')
def digital_accounts_store():
    products=DigitalAccountProduct.query.filter_by(is_available=True).order_by(DigitalAccountProduct.id.desc()).all()
    return render_template('page_digital_accounts_store.html', products=products)

@app.route('/store/accounts/<int:product_id>/buy', methods=['POST'])
@login_required
def buy_digital_account(product_id):
    product=DigitalAccountProduct.query.filter_by(id=product_id,is_available=True).first_or_404()
    user=current_user()
    if user.balance_usd < product.price:
        flash('رصيدك غير كافٍ. اشحن محفظتك ثم أعد المحاولة.','error')
        return redirect(url_for('digital_accounts_store'))
    user.balance_usd-=product.price
    product.is_available=False
    purchase=DigitalAccountPurchase(product_id=product.id,user_id=user.id,price_paid=product.price)
    db.session.add(purchase); db.session.commit()
    send_user_notification(user.id,'تم شراء الحساب',f'بيانات حساب {product.title} جاهزة للعرض.',url_for('my_digital_account',purchase_id=purchase.id))
    return redirect(url_for('my_digital_account',purchase_id=purchase.id))

@app.route('/store/accounts/my')
@login_required
def my_digital_accounts():
    purchases=DigitalAccountPurchase.query.filter_by(user_id=current_user().id).order_by(DigitalAccountPurchase.id.desc()).all()
    return render_template('page_my_digital_accounts.html',purchases=purchases)

@app.route('/store/accounts/purchase/<int:purchase_id>')
@login_required
def my_digital_account(purchase_id):
    purchase=DigitalAccountPurchase.query.filter_by(id=purchase_id,user_id=current_user().id).first_or_404()
    return render_template('page_digital_account_purchase.html',purchase=purchase,account_password=decrypt_store_secret(purchase.product.encrypted_password),username_password=decrypt_store_secret(purchase.product.encrypted_username_password))

@app.route('/admin/digital-accounts',methods=['GET','POST'])
@admin_required
def admin_digital_accounts():
    if request.method=='POST':
        try:
            title=request.form.get('title','').strip()
            email=request.form.get('account_email','').strip()
            password=request.form.get('account_password','').strip()
            account_username=request.form.get('account_username','').strip()
            username_password=request.form.get('username_password','').strip()
            platform=request.form.get('platform','other').strip().lower()
            if platform not in ('instagram','facebook','other'): platform='other'
            price=float(request.form.get('price','0'))
            if not title or not email or not password or price<0: raise ValueError('أدخل بيانات الحساب والسعر بشكل صحيح.')
            if (account_username and not username_password) or (username_password and not account_username): raise ValueError('أدخل يوزر الحساب وكلمة مروره معاً.')
            image=save_uploaded_image('image_file') or request.form.get('image_url','').strip()
            product=DigitalAccountProduct(title=title,game=request.form.get('game','').strip(),platform=platform,account_email=email,
                encrypted_password=encrypt_store_secret(password),account_username=account_username,
                encrypted_username_password=encrypt_store_secret(username_password) if username_password else '',account_id=request.form.get('account_id','').strip(),
                image_url=image,price=price,description=request.form.get('description','').strip())
            db.session.add(product); db.session.commit(); flash('تم إضافة الحساب للمتجر.','success')
        except Exception as exc:
            flash(str(exc) or 'تعذر الإضافة.','error')
        return redirect(url_for('admin_digital_accounts'))
    return render_template('page_admin_digital_accounts.html',products=DigitalAccountProduct.query.order_by(DigitalAccountProduct.id.desc()).all())

@app.route('/admin/digital-accounts/<int:product_id>/toggle',methods=['POST'])
@admin_required
def toggle_digital_account(product_id):
    item=DigitalAccountProduct.query.get_or_404(product_id)
    item.is_available=not item.is_available; db.session.commit()
    return redirect(url_for('admin_digital_accounts'))

@app.route('/admin/digital-accounts/<int:product_id>/delete',methods=['POST'])
@admin_required
def delete_digital_account(product_id):
    item=DigitalAccountProduct.query.get_or_404(product_id)
    if DigitalAccountPurchase.query.filter_by(product_id=item.id).count():
        flash('الحساب له عملية شراء سابقة. أوقف عرضه بدلاً من حذفه.','warning')
    else:
        db.session.delete(item); db.session.commit(); flash('تم حذف الحساب.','success')
    return redirect(url_for('admin_digital_accounts'))

@app.route('/robots.txt')
def robots_txt():
    """Allow search engines to crawl public store pages; keep private areas out."""
    from flask import Response
    site = app.config['SITE_URL']
    body = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /admin\n"
        "Disallow: /profile\n"
        "Disallow: /notifications\n"
        "Disallow: /support/\n"
        "Disallow: /api/\n"
        f"Sitemap: {site}/sitemap.xml\n"
    )
    return Response(body, mimetype='text/plain')

@app.route('/sitemap.xml')
def sitemap_xml():
    """Build a sitemap from public pages and currently available store items."""
    from flask import Response
    from xml.sax.saxutils import escape
    site = app.config['SITE_URL']
    paths = ['/', '/about', '/accounts', '/agents', '/partners']
    # Public category pages (including subcategories) and available product pages.
    paths.extend(f'/category/{category.id}' for category in Category.query.order_by(Category.id.asc()).all())
    paths.extend(f'/product/{service.id}' for service in Service.query.filter_by(is_available=True).order_by(Service.id.asc()).all())
    # Preserve order while removing accidental duplicates.
    paths = list(dict.fromkeys(paths))
    entries = ''.join(f'<url><loc>{escape(site + path)}</loc></url>' for path in paths)
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n'
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
           + entries + '</urlset>')
    return Response(xml, mimetype='application/xml')

@app.route('/')
def index():
    categories = Category.query.filter_by(parent_id=None).order_by(Category.sort_order.asc(), Category.id.asc()).all()
    services = Service.query.order_by(Service.sort_order.asc(), Service.id.desc()).all()
    try:
        featured_ids = json.loads(get_site_setting('featured_service_ids', '[]') or '[]')
        featured_ids = [int(x) for x in featured_ids]
    except Exception:
        featured_ids = []
    featured_services = Service.query.filter(Service.id.in_(featured_ids), Service.is_available.is_(True)).all() if featured_ids else []
    featured_map = {x.id: x for x in featured_services}
    featured_services = [featured_map[x] for x in featured_ids if x in featured_map]
    return render_template('page_index.html', categories=categories, services=services, featured_services=featured_services)

@app.route('/accounts')
def accounts():
    services = Service.query.order_by(Service.sort_order.asc(), Service.id.desc()).all()
    return render_template('page_accounts.html', services=services)

@app.route('/category/<int:category_id>')
def category_services(category_id):
    category = Category.query.get_or_404(category_id)
    services = Service.query.filter_by(category_id=category_id).order_by(Service.sort_order.asc(), Service.id.desc()).all()
    subcategories = Category.query.filter_by(parent_id=category_id).order_by(Category.sort_order.asc(), Category.id.asc()).all()
    return render_template('page_category_services.html', category=category, services=services, subcategories=subcategories)

@app.route('/product/<int:service_id>')
def product_page(service_id):
    service = Service.query.get_or_404(service_id)
    pending_order = session.get('pending_order')
    if pending_order and pending_order.get('service_id') == service.id:
        session.pop('pending_order', None)
    else:
        pending_order = None
    try:
        order_fields = json.loads(service.order_fields or '[]')
        if not isinstance(order_fields, list): order_fields = []
    except (TypeError, ValueError):
        order_fields = []
    order_fields = [str(x).strip() for x in order_fields if str(x).strip()][:5]
    has_custom_order_fields = bool(order_fields)
    if not order_fields:
        order_fields = [service.input_label or 'الرابط أو الآيدي']
    return render_template('page_product_page.html', service=service, pending_order=pending_order, order_fields=order_fields, has_custom_order_fields=has_custom_order_fields)

# Firebase ID tokens are verified against Google's published signing certificates.
# This avoids requiring a private service-account key on the hosting provider.
_FIREBASE_CERT_CACHE = {'expires_at': 0, 'certs': {}}


def _verify_firebase_id_token(id_token):
    import time
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    try:
        encoded_header, encoded_payload, encoded_signature = id_token.split('.')
        def decode_part(value):
            return base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))
        header = json.loads(decode_part(encoded_header))
        claims = json.loads(decode_part(encoded_payload))
        signature = decode_part(encoded_signature)
    except Exception as exc:
        raise ValueError('Malformed Firebase ID token') from exc

    if header.get('alg') != 'RS256' or not header.get('kid'):
        raise ValueError('Unsupported Firebase token signature')

    now = int(time.time())
    if _FIREBASE_CERT_CACHE['expires_at'] <= now or header['kid'] not in _FIREBASE_CERT_CACHE['certs']:
        response = requests.get(
            'https://www.googleapis.com/robot/v1/metadata/x509/securetoken@system.gserviceaccount.com',
            timeout=8,
        )
        response.raise_for_status()
        certs = response.json()
        cache_control = response.headers.get('Cache-Control', '')
        max_age = 3600
        match = re.search(r'max-age=(\d+)', cache_control)
        if match:
            max_age = max(60, min(int(match.group(1)), 86400))
        _FIREBASE_CERT_CACHE.update(certs=certs, expires_at=now + max_age)

    certificate_pem = _FIREBASE_CERT_CACHE['certs'].get(header['kid'])
    if not certificate_pem:
        raise ValueError('Unknown Firebase signing key')
    certificate = x509.load_pem_x509_certificate(certificate_pem.encode('ascii'))
    public_key = certificate.public_key()
    public_key.verify(signature, (encoded_header + '.' + encoded_payload).encode('ascii'), padding.PKCS1v15(), hashes.SHA256())

    project_id = 'nova-store-309d6'
    if claims.get('aud') != project_id or claims.get('iss') != 'https://securetoken.google.com/' + project_id:
        raise ValueError('Firebase token project mismatch')
    if not claims.get('sub') or len(str(claims['sub'])) > 128:
        raise ValueError('Invalid Firebase subject')
    if not isinstance(claims.get('exp'), (int, float)) or claims['exp'] <= now:
        raise ValueError('Expired Firebase token')
    if not isinstance(claims.get('iat'), (int, float)) or claims['iat'] > now + 300 or claims['iat'] < now - 3600:
        raise ValueError('Invalid Firebase token issue time')
    if not isinstance(claims.get('auth_time'), (int, float)) or claims['auth_time'] > now + 300:
        raise ValueError('Invalid Firebase auth time')
    firebase_claims = claims.get('firebase') or {}
    if firebase_claims.get('sign_in_provider') != 'google.com':
        raise ValueError('Token was not issued by Google sign-in')
    return claims


def _safe_local_next(value):
    value = (value or '').strip()
    if value.startswith('/') and not value.startswith('//') and not urlparse(value).netloc:
        return value
    return url_for('index')


def _google_token_from_request():
    payload = request.get_json(silent=True) or {}
    id_token = (payload.get('idToken') or '').strip()
    if not id_token or len(id_token) > 12000:
        return None, None, (jsonify(ok=False, message='تعذر التحقق من جلسة Google. حاول مرة أخرى.'), 400)
    try:
        claims = _verify_firebase_id_token(id_token)
    except Exception:
        app.logger.warning('Firebase ID token verification failed', exc_info=True)
        return None, None, (jsonify(ok=False, message='تعذر التحقق من حساب Google. تأكد من إعداد Firebase ثم أعد المحاولة.'), 401)
    uid = str(claims.get('sub') or '').strip()
    email = str(claims.get('email') or '').strip().lower()
    if not uid or not email or claims.get('email_verified') is not True:
        return None, None, (jsonify(ok=False, message='يجب استخدام حساب Google ببريد إلكتروني موثّق.'), 403)
    return payload, {'uid': uid, 'email': email, 'name': str(claims.get('name') or '').strip()[:120]}, None


def _finish_google_login(user, next_value=''):
    if user.is_banned:
        return jsonify(ok=False, message='هذا الحساب موقوف حالياً.', redirect=url_for('banned_account', user_id=user.id)), 403
    session.clear()
    session.permanent = True
    session['user_id'] = user.id
    session.modified = True
    return jsonify(ok=True, redirect=_safe_local_next(next_value))


@app.route('/auth/google', methods=['POST'])
def google_auth():
    """Validate Google identity; existing users sign in, new users choose a username."""
    payload, identity, error = _google_token_from_request()
    if error:
        return error
    uid, email, display_name = identity['uid'], identity['email'], identity['name']
    try:
        user = User.query.filter_by(firebase_uid=uid).first()
        if user:
            return _finish_google_login(user, payload.get('next'))

        matches = User.query.filter(db.func.lower(User.email) == email).order_by(User.id.asc()).all()
        if len(matches) > 1:
            return jsonify(ok=False, message='يوجد أكثر من حساب قديم بهذا البريد. يرجى التواصل مع الدعم لربط الحساب بأمان.'), 409
        if len(matches) == 1:
            user = matches[0]
            if user.firebase_uid and user.firebase_uid != uid:
                return jsonify(ok=False, message='هذا البريد مرتبط مسبقاً بحساب Google آخر. تواصل مع الدعم.'), 409
            if not user.firebase_uid and (user.role in ('admin', 'employee', 'merchant') or user.is_trusted_merchant) and session.get('user_id') != user.id:
                return jsonify(ok=False, message='هذا حساب إداري أو موظف. سجّل الدخول أولاً بالطريقة القديمة من نفس المتصفح، ثم اضغط متابعة باستخدام Google لربط الحسابين بأمان.'), 409
            user.firebase_uid = uid
            db.session.commit()
            return _finish_google_login(user, payload.get('next'))

        # The email comes from the verified token and is never accepted from form input.
        return jsonify(ok=True, needs_profile=True, email=email, displayName=display_name)
    except Exception:
        db.session.rollback()
        app.logger.exception('Google account lookup failed')
        return jsonify(ok=False, message='حدث خطأ أثناء التحقق من الحساب. حاول لاحقاً.'), 500


@app.route('/auth/google/complete', methods=['POST'])
def google_auth_complete():
    """Create a Google-linked local account after the user chooses a unique username."""
    payload, identity, error = _google_token_from_request()
    if error:
        return error
    username = str(payload.get('username') or '').strip()
    phone = str(payload.get('phone') or '').strip()[:40]
    if not re.fullmatch(r'[A-Za-z0-9_\u0600-\u06FF.-]{3,80}', username):
        return jsonify(ok=False, message='اسم المستخدم يجب أن يكون من 3 إلى 80 حرفاً، ويمكن استخدام الحروف والأرقام والشرطة السفلية.'), 400
    try:
        # Re-check under the write transaction so repeated requests cannot create duplicates.
        user = User.query.filter_by(firebase_uid=identity['uid']).first()
        if user:
            return _finish_google_login(user, payload.get('next'))
        if User.query.filter(db.func.lower(User.username) == username.lower()).first():
            return jsonify(ok=False, message='اسم المستخدم مستخدم بالفعل، اختر اسماً آخر.'), 409
        if User.query.filter(db.func.lower(User.email) == identity['email']).first():
            return jsonify(ok=False, message='يوجد حساب بهذا البريد الإلكتروني. سجّل الدخول بالطريقة القديمة أو تواصل مع الدعم لربطه.'), 409
        user = User(username=username, full_name=identity['name'] or username,
                    email=identity['email'], phone=phone, role='user', firebase_uid=identity['uid'])
        user.set_password(secrets.token_urlsafe(48))
        ensure_referral_code(user)
        db.session.add(user)
        db.session.commit()
        try:
            notify_admins('تسجيل حساب جديد عبر Google', f'تم إنشاء حساب جديد باسم {user.username} ومعرّفه #{user.id}.', url_for('admin_accounts', account_id=user.id))
        except Exception:
            app.logger.exception('Google signup notification failed after account commit')
        return _finish_google_login(user, payload.get('next'))
    except Exception:
        db.session.rollback()
        app.logger.exception('Google account creation failed')
        return jsonify(ok=False, message='تعذر إنشاء الحساب الآن. لم يتم حذف بياناتك، حاول مرة أخرى.'), 500


@app.route('/login', methods=['GET','POST'])
def login():
    if request.method == 'POST':
        user = User.query.filter_by(username=request.form.get('username','').strip()).first()
        if user and user.check_password(request.form.get('password','')):
            if user.is_banned:
                return redirect(url_for('banned_account', user_id=user.id))
            session.clear(); session.permanent = True; session['user_id'] = user.id
            flash('تم تسجيل الدخول بنجاح.', 'success')
            target = (request.form.get('next') or request.args.get('next') or '').strip()
            # Only allow local relative paths; prevent open redirects to external sites.
            if target.startswith('/') and not target.startswith('//') and not urlparse(target).netloc:
                return redirect(target)
            return redirect(url_for('index'))
        flash('اسم المستخدم أو كلمة المرور غير صحيحة.', 'error')
    return render_template('page_login.html', next_url=request.args.get('next', ''))

@app.route('/register', methods=['GET','POST'])
def register():
    if request.method == 'POST':
        username = request.form.get('username','').strip()
        password = request.form.get('password','')
        if len(username) < 3 or len(password) < 8:
            flash('اسم المستخدم 3 أحرف على الأقل وكلمة المرور 8 أحرف على الأقل.', 'error')
        elif User.query.filter_by(username=username).first():
            flash('اسم المستخدم مستخدم بالفعل.', 'error')
        else:
            invite_code = (request.form.get('referral_code') or '').strip().upper()
            inviter = User.query.filter_by(referral_code=invite_code).first() if invite_code else None
            if invite_code and (not inviter or inviter.username == username):
                flash('رمز الدعوة غير صحيح.', 'error')
                return render_template('page_register.html', next_url=request.form.get('next') or request.args.get('next', ''))
            user = User(username=username, full_name=request.form.get('full_name','').strip(), email=request.form.get('email','').strip(), phone=request.form.get('phone','').strip(), referred_by_id=inviter.id if inviter else None)
            user.set_password(password); ensure_referral_code(user); db.session.add(user); db.session.commit()
            notify_admins('تسجيل حساب جديد', f'تم إنشاء حساب جديد باسم {user.username} ومعرّفه #{user.id}.', url_for('admin_accounts', account_id=user.id))
            db.session.commit()
            session.permanent = True
            session['user_id'] = user.id
            flash('تم إنشاء الحساب بنجاح.', 'success')
            target = (request.form.get('next') or request.args.get('next') or '').strip()
            if target.startswith('/') and not target.startswith('//') and not urlparse(target).netloc:
                return redirect(target)
            return redirect(url_for('index'))
    return render_template('page_register.html', next_url=request.form.get('next') or request.args.get('next', ''))

@app.route('/logout')
def logout():
    session.clear()
    return render_template('page_logout.html')

@app.route('/site-lock', methods=['GET'])
def site_lock():
    user = current_user()
    if not user:
        return redirect(url_for('login'))
    lock = SiteLock.query.filter_by(user_id=user.id).first()
    if not lock:
        session['site_unlocked_user_id'] = user.id
        return redirect(url_for('index'))
    if session.get('site_unlocked_user_id') == user.id:
        return redirect(url_for('index'))
    return render_template('page_site_lock.html', user=user)


@app.route('/site-lock/unlock', methods=['POST'])
def site_lock_unlock():
    user = current_user()
    if not user:
        return redirect(url_for('login'))
    lock = SiteLock.query.filter_by(user_id=user.id).first()
    if not lock:
        session['site_unlocked_user_id'] = user.id
        return redirect(url_for('index'))
    now = datetime.utcnow().timestamp()
    blocked_until = float(session.get('site_lock_blocked_until', 0) or 0)
    if now < blocked_until:
        flash('محاولات كثيرة. انتظر دقيقة ثم حاول مجدداً.', 'error')
        return redirect(url_for('site_lock'))
    if check_password_hash(lock.password_hash, request.form.get('site_password', '')):
        session['site_unlocked_user_id'] = user.id
        session.pop('site_lock_attempts', None)
        session.pop('site_lock_blocked_until', None)
        return redirect(url_for('index'))
    attempts = int(session.get('site_lock_attempts', 0) or 0) + 1
    session['site_lock_attempts'] = attempts
    if attempts >= 5:
        session['site_lock_attempts'] = 0
        session['site_lock_blocked_until'] = now + 60
    flash('كلمة مرور قفل الموقع غير صحيحة.', 'error')
    return redirect(url_for('site_lock'))


@app.route('/site-lock/recover', methods=['POST'])
def recover_site_lock():
    user = current_user()
    if not user:
        return redirect(url_for('login'))
    if not user.check_password(request.form.get('account_password', '')):
        flash('كلمة مرور حسابك غير صحيحة.', 'error')
        return redirect(url_for('site_lock'))
    lock = SiteLock.query.filter_by(user_id=user.id).first()
    if lock:
        db.session.delete(lock)
        db.session.commit()
    session['site_unlocked_user_id'] = user.id
    session.pop('site_lock_attempts', None)
    session.pop('site_lock_blocked_until', None)
    flash('تم إلغاء قفل الموقع بعد التحقق من كلمة مرور حسابك.', 'success')
    return redirect(url_for('index'))


@app.route('/profile/site-lock', methods=['POST'])
@login_required
def configure_site_lock():
    user = current_user()
    if not user.check_password(request.form.get('account_password', '')):
        flash('كلمة مرور حسابك غير صحيحة، لم يتم تغيير إعداد القفل.', 'error')
        return redirect(url_for('profile'))
    lock = SiteLock.query.filter_by(user_id=user.id).first()
    action = request.form.get('action', 'enable')
    if action == 'disable':
        if lock:
            db.session.delete(lock)
            db.session.commit()
        session['site_unlocked_user_id'] = user.id
        flash('تم إيقاف قفل الموقع.', 'success')
        return redirect(url_for('profile'))
    password = request.form.get('site_password', '')
    confirm = request.form.get('confirm_site_password', '')
    if len(password) < 8:
        flash('اجعل كلمة مرور قفل الموقع 8 أحرف على الأقل.', 'error')
    elif password != confirm:
        flash('تأكيد كلمة المرور غير مطابق.', 'error')
    else:
        if not lock:
            lock = SiteLock(user_id=user.id, password_hash=generate_password_hash(password))
            db.session.add(lock)
        else:
            lock.password_hash = generate_password_hash(password)
        db.session.commit()
        session.pop('site_unlocked_user_id', None)
        flash('تم تفعيل قفل الموقع. أدخل كلمة مرور القفل للمتابعة.', 'success')
    return redirect(url_for('profile'))


@app.route('/profile', methods=['GET','POST'])
@login_required
def profile():
    user = current_user()
    if request.method == 'POST':
        user.full_name = request.form.get('full_name', user.full_name).strip()
        user.email = request.form.get('email', user.email).strip()
        user.phone = request.form.get('phone', user.phone).strip()
        db.session.commit(); flash('تم تحديث بياناتك.', 'success'); return redirect(url_for('profile'))
    ensure_referral_code(user); db.session.commit()
    return render_template('page_profile.html', user=user, social_links=SocialLink.query.order_by(SocialLink.platform.asc()).all(), social_reward_requests=SocialRewardRequest.query.filter_by(user_id=user.id).order_by(SocialRewardRequest.id.desc()).limit(5).all(), site_lock_enabled=SiteLock.query.filter_by(user_id=user.id).first() is not None,
        merchant_application=MerchantApplication.query.filter_by(user_id=user.id).order_by(MerchantApplication.id.desc()).first(),
        api_application=ApiApplication.query.filter_by(user_id=user.id).order_by(ApiApplication.id.desc()).first(),
        api_key=decrypt_store_secret(ApiApplication.query.filter_by(user_id=user.id,status='approved').order_by(ApiApplication.id.desc()).first().encrypted_key) if ApiApplication.query.filter_by(user_id=user.id,status='approved').order_by(ApiApplication.id.desc()).first() else '')


def get_merchant_verification_config():
    return MerchantVerificationConfig.query.order_by(MerchantVerificationConfig.id.asc()).first()


def verify_merchant_document_with_gemini(image_bytes, mime_type, entered_name, entered_national_id, document_type):
    config = get_merchant_verification_config()
    if not config or not config.is_enabled or not config.encrypted_api_key:
        raise ValueError('التحقق الذكي غير مفعّل حالياً. يرجى المحاولة لاحقاً.')
    api_key = reveal_api_key(config.encrypted_api_key)
    model = (config.model or 'gemini-2.5-flash').strip()
    endpoint = f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent'
    prompt = '''افحص الوثيقة السورية المرفقة وفق نوعها المحدد من المستخدم، لمطابقة البيانات الظاهرة فقط. الأنواع المحتملة: هوية قديمة، هوية تالفة، إخراج قيد. ميّز بين هذه الأنواع ولا تصنف الوثيقة من شكلها وحده إذا لم تكن واضحة. استخرج الاسم الكامل والرقم الوطني فقط إذا كانا مقروءين بوضوح، ولا تخمّن أو تستنتج أرقاماً ناقصة. في الهوية التالفة افحص مواضع النص الظاهرة بعناية، وقد يظهر الرقم الوطني في الجزء السفلي من الوثيقة؛ لا تفترض موضعاً ثابتاً ولا تقبل رقماً غير مقروء. في إخراج القيد ابحث عن الرقم الوطني ضمن بيانات صاحب القيد. حدّد إن كانت تبدو وثيقة سورية من النوع المختار، لكن لا تدّعِ التحقق من قاعدة بيانات حكومية أو أصالة الوثيقة. قارن الاسم والرقم المستخرجين بالقيم المدخلة حرفياً/رقمياً. أعد JSON فقط بالمفاتيح: document_type, appears_syrian_official_document (boolean), extracted_full_name, extracted_national_id, name_match (boolean), national_id_match (boolean), confidence (number 0..1), readable (boolean), notes. إذا كان أي حقل غير مقروء اجعل readable=false والمطابقة false. لا تقبل المطابقة التقريبية للاسم أو الرقم.'''
    user_payload = prompt + '\nنوع الوثيقة الذي اختاره المستخدم: ' + document_type + '\nالاسم المدخل: ' + entered_name + '\nالرقم الوطني المدخل: ' + entered_national_id
    response = requests.post(endpoint, params={'key': api_key}, json={
        'contents': [{'role':'user','parts':[{'text':user_payload},{'inlineData':{'mimeType':mime_type,'data':base64.b64encode(image_bytes).decode('ascii')}}]}],
        'generationConfig': {'temperature':0, 'responseMimeType':'application/json', 'maxOutputTokens':700}
    }, timeout=(10,45))
    try: payload=response.json()
    except ValueError: payload={}
    if not response.ok:
        err=(payload.get('error') or {}).get('message','تعذر الاتصال بخدمة Gemini') if isinstance(payload,dict) else 'تعذر الاتصال بخدمة Gemini'
        raise ValueError(f'فشل فحص Gemini ({response.status_code}): {str(err)[:220]}')
    parts=((((payload.get('candidates') or [{}])[0].get('content') or {}).get('parts')) or [])
    raw='\n'.join(x.get('text','') for x in parts if isinstance(x,dict)).strip()
    raw=re.sub(r'^```(?:json)?\s*|\s*```$', '', raw, flags=re.I)
    try: result=json.loads(raw)
    except Exception: raise ValueError('لم نستطع قراءة نتيجة التحقق. أعد رفع صورة أوضح.')
    return result


@app.route('/profile/merchant-request',methods=['POST'])
@login_required
def merchant_request():
    user=current_user()
    if user.is_trusted_merchant or user.role=='merchant':
        flash('حسابك تاجر بالفعل.','info'); return redirect(url_for('profile'))
    real_name=' '.join(request.form.get('real_name','').split())
    national_id=re.sub(r'\s+','',request.form.get('national_id','')).translate(str.maketrans('٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹','01234567890123456789'))
    document_type=(request.form.get('document_type') or '').strip()
    allowed_document_types={'old_id':'هوية قديمة','damaged_id':'هوية تالفة','civil_extract':'إخراج قيد'}
    if document_type not in allowed_document_types:
        flash('اختر نوع الوثيقة قبل المتابعة.','error'); return redirect(url_for('profile'))
    document=request.files.get('identity_document')
    if len(real_name.split()) < 2 or len(real_name)>180:
        flash('أدخل الاسم كما يظهر تماماً على الوثيقة.','error'); return redirect(url_for('profile'))
    if not national_id or len(national_id)<6 or len(national_id)>24 or not national_id.isdigit():
        flash('أدخل الرقم الوطني بالأرقام فقط وتأكد من صحته.','error'); return redirect(url_for('profile'))
    if not document or not document.filename:
        flash('ارفع صورة واضحة للهوية أو الوثيقة السورية الرسمية.','error'); return redirect(url_for('profile'))
    raw=document.read(); mime=(document.mimetype or '').lower()
    allowed={'image/jpeg':'jpg','image/png':'png','image/webp':'webp'}
    if mime not in allowed or len(raw)>8*1024*1024 or len(raw)<1000:
        flash('ارفع صورة JPG أو PNG أو WebP بحجم لا يتجاوز 8 ميغابايت.','error'); return redirect(url_for('profile'))
    try:
        Image.open(io.BytesIO(raw)).verify()
        result=verify_merchant_document_with_gemini(raw,mime,real_name,national_id,allowed_document_types[document_type])
    except Exception as exc:
        flash('تعذر إتمام التحقق: '+str(exc)[:260],'error'); return redirect(url_for('profile'))
    def _clean_name(value):
        return ' '.join(str(value or '').split()).casefold()
    def _clean_number(value):
        return re.sub(r'\D','',str(value or '')).translate(str.maketrans('٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹','01234567890123456789'))
    exact_name_match = _clean_name(result.get('extracted_full_name')) == _clean_name(real_name)
    exact_number_match = _clean_number(result.get('extracted_national_id')) == _clean_number(national_id)
    matched=bool(result.get('readable') and result.get('appears_syrian_official_document') and result.get('name_match') and result.get('national_id_match') and exact_name_match and exact_number_match)
    try: confidence=float(result.get('confidence',0) or 0)
    except (TypeError,ValueError): confidence=0
    matched=matched and confidence>=0.92
    private_dir=os.path.join(app.instance_path,'private_merchant_documents'); os.makedirs(private_dir,exist_ok=True)
    filename=f'merchant_{user.id}_{uuid.uuid4().hex}.{allowed[mime]}'
    with open(os.path.join(private_dir,filename),'wb') as f: f.write(raw)
    req=MerchantApplication(user_id=user.id,real_name=real_name,details='طلب تاجر موثق بمطابقة Gemini · نوع الوثيقة: '+allowed_document_types[document_type],
        status='approved' if matched else 'pending',national_id_encrypted=protect_api_key(national_id),document_path=filename,document_mime=mime,
        verification_status='matched' if matched else 'needs_review',
        verification_result=json.dumps({k:result.get(k) for k in ('document_type','appears_syrian_official_document','extracted_full_name','name_match','national_id_match','confidence','readable','notes')},ensure_ascii=False)[:4000],
        verified_at=datetime.utcnow() if matched else None)
    db.session.add(req)
    if matched and user.role!='admin':
        user.full_name=real_name; user.role='merchant'; user.is_trusted_merchant=True
    db.session.commit()
    if matched:
        send_user_notification(user.id,'تم تفعيل حساب التاجر','تمت مطابقة الاسم والرقم الوطني مع البيانات المقروءة من الوثيقة بواسطة Gemini، وتم تفعيل حساب التاجر تلقائياً. هذا فحص بصري وليس تحققاً من السجلات الحكومية.',url_for('profile'))
        flash('تمت مطابقة البيانات وتفعيل حساب التاجر تلقائياً.','success')
    else:
        send_user_notification(user.id,'طلب التاجر يحتاج مراجعة','لم يتمكن الفحص الآلي من تأكيد تطابق جميع البيانات. طلبك بانتظار المراجعة أو إعادة رفع صورة أوضح.',url_for('profile'))
        flash('لم تتطابق البيانات بشكل مؤكد؛ تم تحويل الطلب للمراجعة دون تفعيل التاجر.','warning')
    db.session.commit(); return redirect(url_for('profile'))


@app.route('/admin/merchant-verification/document/<int:req_id>')
@admin_required
def admin_merchant_document(req_id):
    req=MerchantApplication.query.get_or_404(req_id)
    if not req.document_path: abort(404)
    path=os.path.join(app.instance_path,'private_merchant_documents',os.path.basename(req.document_path))
    if not os.path.isfile(path): abort(404)
    return send_file(path,mimetype=req.document_mime or 'application/octet-stream',as_attachment=False,download_name='merchant_identity_document')


@app.route('/admin/merchant-verification/test',methods=['POST'])
@admin_required
def admin_merchant_verification_test():
    config=get_merchant_verification_config()
    if not config or not config.encrypted_api_key:
        flash('لا يوجد مفتاح Gemini محفوظ. أدخل المفتاح واحفظه أولاً ثم اختبر الاتصال.','error')
        return redirect(url_for('admin_requests_extra'))
    try:
        api_key=reveal_api_key(config.encrypted_api_key)
        model=(config.model or 'gemini-2.5-flash').strip()
        endpoint=f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent'
        response=requests.post(endpoint,params={'key':api_key},json={
            'contents':[{'role':'user','parts':[{'text':'أجب بكلمة واحدة: متصل'}]}],
            'generationConfig':{'temperature':0,'maxOutputTokens':12}
        },timeout=(8,25))
        try: payload=response.json()
        except ValueError: payload={}
        if not response.ok:
            err=(payload.get('error') or {}).get('message','رفض Gemini الاتصال') if isinstance(payload,dict) else 'رفض Gemini الاتصال'
            raise ValueError(f'HTTP {response.status_code}: {str(err)[:220]}')
        parts=((((payload.get('candidates') or [{}])[0].get('content') or {}).get('parts')) or [])
        answer=' '.join(x.get('text','') for x in parts if isinstance(x,dict)).strip()
        if not answer: raise ValueError('وصل الرد من Gemini لكن لم يصل محتوى صالح.')
        flash('✓ Gemini متصل ويعمل بنجاح · النموذج: '+model+' · الرد: '+answer[:60],'success')
    except Exception as exc:
        flash('✕ فشل اتصال Gemini: '+str(exc)[:260],'error')
    return redirect(url_for('admin_requests_extra'))


@app.route('/admin/merchant-verification/save',methods=['POST'])
@admin_required
def admin_merchant_verification_save():
    config=get_merchant_verification_config()
    if not config: config=MerchantVerificationConfig(); db.session.add(config)
    new_key=(request.form.get('api_key') or '').strip()
    if new_key: config.encrypted_api_key=protect_api_key(new_key)
    if request.form.get('clear_api_key')=='1': config.encrypted_api_key=''; config.is_enabled=False
    config.model=(request.form.get('model') or 'gemini-2.5-flash').strip()[:120]
    config.is_enabled=bool(config.encrypted_api_key) and request.form.get('is_enabled')=='1'
    db.session.commit(); flash('تم حفظ إعدادات التحقق من وثائق التجار.','success')
    return redirect(url_for('admin_requests_extra'))

@app.route('/profile/api-request',methods=['POST'])
@login_required
def api_request():
    pending=ApiApplication.query.filter_by(user_id=current_user().id,status='pending').first()
    if pending: flash('لديك طلب API قيد المراجعة.','warning')
    else:
        req=ApiApplication(user_id=current_user().id,website_url=request.form.get('website_url','').strip(),details=request.form.get('details','').strip())
        db.session.add(req); db.session.commit()
        notify_admins('طلب ربط API',f'{current_user().username} طلب API لموقعه: {req.website_url}',url_for('admin_requests_extra'))
        db.session.commit(); flash('تم إرسال طلب API.','success')
    return redirect(url_for('profile'))

@app.route('/admin/requests-extra')
@admin_required
def admin_requests_extra():
    return render_template('page_admin_requests_extra.html',merchant_requests=MerchantApplication.query.order_by(MerchantApplication.id.desc()).all(),api_requests=ApiApplication.query.order_by(ApiApplication.id.desc()).all(),merchant_verification_config=get_merchant_verification_config())

@app.route('/admin/merchant-application/<int:req_id>',methods=['POST'])
@admin_required
def admin_merchant_application(req_id):
    req=MerchantApplication.query.get_or_404(req_id)
    action=request.form.get('action')
    if action=='approve':
        req.status='approved'
        # Keep administrator accounts administrators even if an admin reviews
        # their own test application or an old application exists for that user.
        if req.user.role != 'admin':
            req.user.is_trusted_merchant=True
            req.user.role='merchant'
        try:
            req.weekly_bonus=max(0.0,float(request.form.get('weekly_bonus',req.weekly_bonus or 0) or 0))
        except (TypeError, ValueError):
            req.weekly_bonus=0.0
        req.last_bonus_at=datetime.utcnow()
        send_user_notification(req.user_id,'تم قبول طلب التاجر','تم تفعيل حساب التاجر.',url_for('profile'))
    elif action=='reject':
        req.status='rejected'
        if req.user.role != 'admin':
            req.user.is_trusted_merchant=False
            if req.user.role == 'merchant': req.user.role='user'
        send_user_notification(req.user_id,'تم رفض طلب التاجر','تم تغيير حالة طلب التاجر. يمكنك التواصل مع الدعم.',url_for('support'))
    else:
        flash('إجراء غير صالح.', 'error')
        return redirect(url_for('admin_requests_extra'))
    db.session.commit(); flash('تم تحديث حالة التاجر ويمكنك عكس القرار لاحقاً.', 'success')
    return redirect(url_for('admin_requests_extra'))

@app.route('/admin/merchant-bonus/<int:req_id>',methods=['POST'])
@admin_required
def admin_merchant_bonus(req_id):
    req=MerchantApplication.query.get_or_404(req_id)
    req.weekly_bonus=max(0,float(request.form.get('weekly_bonus','0')))
    db.session.commit()
    flash('تم تحديث مبلغ الدفعة الأسبوعية.','success')
    return redirect(url_for('admin_requests_extra'))

@app.route('/admin/api-application/<int:req_id>',methods=['POST'])
@admin_required
def admin_api_application(req_id):
    req=ApiApplication.query.get_or_404(req_id)
    if request.form.get('action')=='approve':
        req.status='approved'
        if not req.encrypted_key:
            token='nova_'+base64.urlsafe_b64encode(os.urandom(36)).decode().rstrip('=')
            req.encrypted_key=encrypt_store_secret(token)
        send_user_notification(req.user_id,'تمت الموافقة على طلب API','تم إنشاء مفتاح API. افتح ملفك الشخصي لعرض المفتاح.',url_for('profile'))
    else:
        req.status='rejected'
        send_user_notification(req.user_id,'تم رفض طلب API','تم رفض طلب الربط. يمكنك التواصل مع الدعم.',url_for('support'))
    db.session.commit(); flash('تم تحديث طلب API.','success')
    return redirect(url_for('admin_requests_extra'))

def api_user_from_request():
    token=request.headers.get('Authorization','').replace('Bearer ','',1).strip()
    if not token: token=request.headers.get('X-NOVA-API-Key','').strip()
    if not token: return None
    for application in ApiApplication.query.filter_by(status='approved').all():
        if application.encrypted_key and decrypt_store_secret(application.encrypted_key)==token:
            return application.user
    return None

@app.route('/api/docs')
@login_required
def api_docs():
    return render_template('page_api_docs.html')

@app.route('/api/v1/catalog',methods=['GET'])
def public_api_catalog():
    user=api_user_from_request()
    if not user: return jsonify(error='unauthorized'),401
    services=Service.query.filter_by(is_available=True).order_by(Service.sort_order.asc(),Service.id.asc()).all()
    return jsonify(items=[{'id':s.id,'name':s.name,'category':s.category.name if s.category else '',
        'price':s.price,'type':s.service_type,'minimum':s.min_quantity,'maximum':s.max_quantity,
        'description':s.description} for s in services])

@app.route('/api/v1/balance',methods=['GET'])
def public_api_balance():
    user=api_user_from_request()
    if not user: return jsonify(error='unauthorized'),401
    return jsonify(user_id=user.id,balance=round(user.balance_usd,2),currency='USD')


@app.route('/api/v1/order', methods=['POST'])
def public_api_create_order():
    """Create a NOVA order for an approved API customer and debit their NOVA wallet."""
    user = api_user_from_request()
    if not user:
        return jsonify(success=False, error='unauthorized', message='مفتاح API غير صحيح أو غير معتمد.'), 401
    data = request.get_json(silent=True) or request.form
    try:
        service_id = int(data.get('service_id', 0))
    except (TypeError, ValueError):
        return jsonify(success=False, error='invalid_service_id'), 400
    service = Service.query.get(service_id)
    if not service or not service.is_available:
        return jsonify(success=False, error='service_unavailable', message='الخدمة غير موجودة أو غير متاحة.'), 404
    link = str(data.get('link', '')).strip()
    if not link:
        return jsonify(success=False, error='missing_link', message='حقل link مطلوب.'), 400
    if service.service_type in ('manual', 'smm_fixed', 'smm_fixed_input', 'digital_no_fields'):
        quantity = 1
        total = float(service_price_for(user, service) or 0)
    else:
        try:
            quantity = int(data.get('quantity', service.min_quantity or 1))
        except (TypeError, ValueError):
            return jsonify(success=False, error='invalid_quantity'), 400
        minimum, maximum = int(service.min_quantity or 1), int(service.max_quantity or 10000)
        if quantity < minimum or quantity > maximum:
            return jsonify(success=False, error='quantity_out_of_range', minimum=minimum, maximum=maximum), 400
        rate = service_price_for(user, service, quantity_rate=True)
        total = float(rate) * quantity / 1000
    if service.discount_active:
        pct = max(0.0, min(100.0, float(service.discount_percent or 0)))
        total = max(0.0, float(total or 0) * (1.0 - pct / 100.0))
    if total <= 0:
        return jsonify(success=False, error='invalid_service_price'), 409
    # Check balance before contacting a provider; debit only after provider acceptance.
    if float(user.balance_usd or 0) + 1e-9 < total:
        return jsonify(success=False, error='insufficient_balance', balance=round(float(user.balance_usd or 0), 2), required=round(total, 4), currency='USD'), 402
    provider_order_id = ''
    provider_order_uuid = ''
    if service.service_type in ('smm', 'smm_fixed', 'smm_fixed_input'):
        provider = SMMProvider.query.filter_by(id=service.api_provider_id, is_active=True).first() if service.api_provider_id else None
        if not provider or not service.api_service_id:
            notify_admins('تنبيه: مزوّد API غير متاح', f'طلب API خارجي للخدمة {service.name} تعذّر لأن المزوّد غير مربوط أو متوقف. حساب API المستخدم #{user.id}.', url_for('admin_catalog_page'))
            db.session.commit()
            return jsonify(success=False, error='provider_not_configured', message='الخدمة غير مربوطة بمزوّد بشكل صحيح.'), 409
        try:
            if provider.api_protocol == 'samacard':
                sama_uuid = str(uuid.uuid4())
                sama_params = {'qty': int(quantity), 'order_uuid': sama_uuid}
                if link:
                    sama_params['playerId'] = link
                result = samacard_request(provider, 'GET', f'client/api/newOrder/{service.api_service_id}/params',
                    params=sama_params, timeout=35)
                body = result.get('data', result) if isinstance(result, dict) else {}
                remote_id = body.get('order_id', body.get('id', body.get('order'))) if isinstance(body, dict) else None
                if isinstance(body, dict) and str(body.get('status', '')).lower() in ('reject', 'failed', 'error'):
                    raise ValueError('SamaCard رفض الطلب.')
            elif provider.api_protocol == 'alwan_store':
                result = alwan_store_request(provider, 'POST', f'client/api/newOrder/{service.api_service_id}/params/',
                    {'qty': int(quantity), 'playerId': link, 'order_uuid': str(uuid.uuid4())}, timeout=35)
                body = result.get('data', result) if isinstance(result, dict) else {}
                remote_id = body.get('order_id', body.get('id', body.get('order'))) if isinstance(body, dict) else None
                if isinstance(body, dict) and str(body.get('status', '')).lower() == 'reject':
                    raise ValueError('علوان ستور رفض الطلب.')
            elif provider.api_protocol == 'syria_market':
                result = syria_market_request(provider, 'POST', 'orders', {
                    'product_id': str(service.api_service_id), 'qty': int(quantity),
                    'params': {'playerId': link}
                }, timeout=35)
                body = result.get('data', result) if isinstance(result, dict) else {}
                remote_id = body.get('order_id', body.get('id', body.get('order'))) if isinstance(body, dict) else None
            else:
                payload = {'key': reveal_api_key(provider.api_key), 'action': 'add', 'service': str(service.api_service_id), 'link': link, 'quantity': str(quantity)}
                response = requests.post(provider.api_url, data=payload, headers={'Content-Type': 'application/x-www-form-urlencoded'}, timeout=30)
                response.raise_for_status(); result = response.json()
                if not isinstance(result, dict) or result.get('error'):
                    raise ValueError(str(result.get('error') if isinstance(result, dict) else 'Invalid provider response'))
                remote_id = result.get('order')
            if remote_id in (None, ''): raise ValueError('لم يرجع المزوّد رقم الطلب.')
            provider_order_id = str(remote_id)
        except Exception as exc:
            app.logger.warning('API customer provider order failed: %s', exc)
            provider_label = provider.name if provider else f'المزوّد #{service.api_provider_id or "غير محدد"}'
            notify_admins('فشل طلب API خارجي', f'فشل تنفيذ طلب API للخدمة «{service.name}» من حساب المستخدم #{user.id}. المزوّد: {provider_label}. السبب: {str(exc)[:260]}. لم يتم خصم الرصيد.', url_for('admin_orders_page'))
            db.session.commit()
            return jsonify(success=False, error='provider_rejected', message='المزوّد لم يقبل الطلب. تم تنبيه الإدارة ولم يتم خصم رصيدك.'), 502
    # Recheck balance immediately before debit to reduce concurrent overspending.
    db.session.refresh(user)
    if float(user.balance_usd or 0) + 1e-9 < total:
        return jsonify(success=False, error='insufficient_balance', message='الرصيد لم يعد كافياً. لم يتم تسجيل الطلب.'), 402
    user.balance_usd = float(user.balance_usd or 0) - total
    order = Order(user_id=user.id, service_id=service.id, service_name=service.name, link=link,
                  quantity=quantity, total_price=total,
                  status=('قيد التنفيذ' if service.service_type in ('smm', 'smm_fixed', 'smm_fixed_input') else 'قيد المراجعة'),
                  provider_order_id=provider_order_id)
    db.session.add(order)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        app.logger.exception('Could not save API order after provider response')
        return jsonify(success=False, error='order_save_failed', message='تعذر حفظ الطلب. تواصل مع الدعم قبل إعادة المحاولة.'), 500
    notify_admins(f'طلب API جديد #{order.id}', f'المستخدم {user.username} (#{user.id}) أرسل طلب API للخدمة {service.name} بقيمة ${format_money(total)}.', url_for('admin'))
    db.session.commit()
    return jsonify(success=True, order_id=order.id, service_id=service.id, service=service.name,
                   quantity=quantity, charge=round(total, 4), balance=round(float(user.balance_usd), 2),
                   currency='USD', status=order.status, provider_order_id=provider_order_id), 201


@app.route('/api/v1/orders', methods=['GET'])
def public_api_orders():
    user = api_user_from_request()
    if not user:
        return jsonify(success=False, error='unauthorized'), 401
    try:
        limit = min(max(int(request.args.get('limit', 50)), 1), 100)
    except (TypeError, ValueError):
        limit = 50
    orders = Order.query.filter_by(user_id=user.id).order_by(Order.id.desc()).limit(limit).all()
    active_provider_orders = (Order.query.join(Service, Order.service_id == Service.id)
        .filter(Order.user_id == user.id, db.or_(Order.provider_order_id != '', Order.provider_order_uuid != ''),
                Order.admin_status_override.is_(False), Service.service_type.in_(('smm', 'smm_fixed', 'smm_fixed_input')),
                Order.status.notin_(('مكتمل', 'تم استرداد المبلغ', 'مرفوض')))
        .order_by(Order.id.desc()).limit(10).all())
    for order in active_provider_orders:
        refresh_api_order_status(order)
    return jsonify(success=True, orders=[{'order_id': o.id, 'service_id': o.service_id, 'service': o.service_name,
        'link': o.link, 'quantity': o.quantity, 'charge': round(o.total_price, 4), 'status': o.status,
        'created_at': o.created_at.isoformat() if o.created_at else None, 'delivery': o.delivery_details} for o in orders])

@app.route('/profile/change_password', methods=['POST'])
@login_required
def change_profile_password():
    user = current_user()
    current = request.form.get('current_password', '')
    new = request.form.get('new_password', '')
    confirm = request.form.get('confirm_password', '')
    if not user.check_password(current):
        flash('كلمة المرور الحالية غير صحيحة.', 'error')
    elif len(new) < 8:
        flash('كلمة المرور الجديدة يجب أن تكون 8 أحرف على الأقل.', 'error')
    elif new != confirm:
        flash('تأكيد كلمة المرور غير مطابق.', 'error')
    else:
        user.set_password(new); db.session.commit(); flash('تم تغيير كلمة المرور بنجاح.', 'success')
    return redirect(url_for('profile'))

@app.route('/verification', methods=['GET', 'POST'])
@login_required
def verification():
    user = current_user()
    latest = VerificationRequest.query.filter_by(user_id=user.id).order_by(VerificationRequest.id.desc()).first()
    if request.method == 'POST':
        if user.is_verified:
            flash('حسابك موثّق بالفعل.', 'success')
            return redirect(url_for('verification'))
        if latest and latest.status == 'pending':
            flash('لديك طلب توثيق قيد المراجعة بالفعل.', 'error')
            return redirect(url_for('verification'))
        email = request.form.get('email', '').strip()
        phone = request.form.get('phone', '').strip()
        gender = request.form.get('gender', '').strip()
        age = request.form.get('age', type=int)
        if not email or not phone or gender not in ('ذكر', 'أنثى', 'أفضل عدم الإجابة') or age is None or age < 13 or age > 120:
            flash('تحقق من البريد ورقم الهاتف والجنس والعمر (13 إلى 120).', 'error')
            return redirect(url_for('verification'))
        req = VerificationRequest(user_id=user.id, full_name=user.full_name or user.username, email=email, phone=phone, gender=gender, age=age, status='pending')
        db.session.add(req)
        user.email = email; user.phone = phone
        db.session.commit()
        notify_admins('طلب توثيق جديد', f'أرسل {user.username} طلب توثيق حساب للمراجعة.', url_for('admin'))
        db.session.commit()
        flash('تم إرسال طلب التوثيق للإدارة للمراجعة.', 'success')
        return redirect(url_for('verification'))
    return render_template('page_verification.html', user=user, latest=latest)

def refund_order_once(order, reason=''):
    """Credit the customer's site price exactly once, even if two status checks race."""
    if order.refunded:
        return False
    user = db.session.get(User, order.user_id)
    if not user:
        app.logger.error('Cannot refund order #%s: user #%s is missing', order.id, order.user_id)
        return False
    # Atomic conditional update prevents duplicate wallet credits from concurrent API/admin requests.
    claimed = db.session.execute(
        db.update(Order).where(Order.id == order.id, Order.refunded.is_(False)).values(refunded=True)
    )
    if claimed.rowcount != 1:
        db.session.refresh(order)
        return False
    amount = max(0.0, float(order.total_price or 0))
    user.balance_usd = round(float(user.balance_usd or 0) + amount, 4)
    order.refunded = True
    if reason:
        order.status_note = reason[:1000]
    return True


def refresh_api_order_status(order):
    """Refresh provider-backed orders using the same SMM API used to create them."""
    if order.admin_status_override or (not order.provider_order_id and not getattr(order, 'provider_order_uuid', '')) or not order.service:
        return
    if order.status in ('مكتمل', 'تم استرداد المبلغ', 'مرفوض'):
        return
    if order.service.service_type not in ('smm', 'smm_fixed', 'smm_fixed_input') or not order.service.api_provider_id:
        return
    provider = SMMProvider.query.filter_by(id=order.service.api_provider_id, is_active=True).first()
    if not provider:
        notify_provider_outage(order.service.api_provider_id or 0, 'تنبيه: مزوّد API متوقف أو غير موجود', f'الطلب #{order.id} مرتبط بمزوّد API غير نشط أو محذوف. الخدمة: {order.service_name}. يرجى مراجعة إعدادات المزوّد.')
        return
    try:
        if provider.api_protocol == 'gh_store':
            checked = gh_store_request(provider, 'GET', f'orders/{order.provider_order_id}', timeout=12)
            payload = gh_unwrap(checked, 'order')
            if isinstance(payload, dict) and payload.get('delivery'):
                order.delivery_details = json.dumps(payload.get('delivery'), ensure_ascii=False)[:10000]
        elif provider.api_protocol == 'serva':
            payload = serva_api_request(provider, {'action': 'status', 'order': str(order.provider_order_id)}, timeout=12)
            payload = payload.get(str(order.provider_order_id), payload) if isinstance(payload, dict) else {}
            if isinstance(payload, dict) and payload.get('delivery'):
                order.delivery_details = str(payload.get('delivery'))[:10000]
        elif provider.api_protocol == 'samacard':
            # SamaCard documents uuid=1 as lookup by the original order_uuid, not provider order_id.
            lookup_value = order.provider_order_uuid or str(order.provider_order_id)
            checked = samacard_request(provider, 'GET', 'client/api/check', params={'orders': json.dumps([lookup_value]), 'uuid': 1}, timeout=12)
            rows = checked.get('data', checked) if isinstance(checked, dict) else checked
            payload = rows[0] if isinstance(rows, list) and rows else (rows if isinstance(rows, dict) else {})
        elif provider.api_protocol == 'alwan_store':
            checked = alwan_store_request(provider, 'GET', 'client/api/check/', params={'orders': json.dumps([str(order.provider_order_id)])}, timeout=8)
            rows = checked.get('data', checked) if isinstance(checked, dict) else checked
            payload = rows[0] if isinstance(rows, list) and rows else (rows if isinstance(rows, dict) else {})
        elif provider.api_protocol == 'syria_market':
            payload = syria_market_request(provider, 'GET', f'orders/{order.provider_order_id}', timeout=8)
            payload = payload.get('data', payload) if isinstance(payload, dict) else {}
        else:
            response = requests.post(provider.api_url,
                data={'key': reveal_api_key(provider.api_key), 'action': 'status', 'order': order.provider_order_id},
                headers={'Content-Type': 'application/x-www-form-urlencoded'}, timeout=5)
            response.raise_for_status(); payload = response.json()
        if not isinstance(payload, dict) or payload.get('error'): return
        raw = str(payload.get('status', payload.get('state', ''))).strip().lower().replace('-', '_')
        status_map = {
            'pending': 'قيد الانتظار', 'wait': 'قيد الانتظار', 'accept': 'قيد التنفيذ', 'in progress': 'قيد التنفيذ', 'in_progress': 'قيد التنفيذ',
            'processing': 'قيد التنفيذ', 'running': 'قيد التنفيذ',
            'completed': 'مكتمل', 'complete': 'مكتمل', 'success': 'مكتمل',
            'partial': 'مكتمل جزئياً', 'canceled': 'فشل الطلب', 'cancelled': 'فشل الطلب',
            'failed': 'فشل الطلب', 'failure': 'فشل الطلب', 'reject': 'فشل الطلب', 'refunded': 'تم استرداد المبلغ',
            'delivered': 'مكتمل',
        }
        new_status = status_map.get(raw)
        if not new_status:
            return
        # Failed/cancelled/refunded provider orders return the site-charged price once only.
        refund_changed = False
        if raw in ('failed', 'failure', 'reject', 'canceled', 'cancelled', 'refunded'):
            refund_changed = refund_order_once(order, f'استرداد تلقائي بسبب حالة مزوّد الخدمة: {raw}')
        if new_status == order.status:
            if refund_changed:
                send_user_notification(order.user_id, f'استرداد مبلغ الطلب #{order.id}',
                    f'أعاد مزوّد الخدمة حالة الطلب إلى {new_status}، وتم إرجاع ${format_money(order.total_price)} إلى رصيدك.',
                    url_for('my_orders'))
                db.session.commit()
            return
        previous = order.status
        order.status = new_status
        if new_status == 'فشل الطلب' and previous != 'فشل الطلب':
            provider_label = provider.name if provider else 'مزوّد غير معروف'
            refund_label = 'تم استرداد المبلغ تلقائياً' if refund_changed else 'يرجى مراجعة الرصيد'
            notify_admins(f'فشل شحن الطلب #{order.id}', f'أعاد المزوّد {provider_label} حالة الطلب «{order.service_name}» إلى فشل. المستخدم #{order.user_id}. {refund_label}.', url_for('admin_orders_page'))
        send_user_notification(
            order.user_id,
            f'تحديث حالة الطلب #{order.id}',
            f'تم تحديث حالة طلب {order.service_name} من «{previous}» إلى «{new_status}». ' + (f'تم إرجاع ${format_money(order.total_price)} إلى رصيدك.' if refund_changed else ''),
            url_for('my_orders'),
        )
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        app.logger.warning('Could not refresh provider status for local order #%s: %s', order.id, exc)
        try:
            notify_provider_outage(provider, 'تنبيه: تعذّر الاتصال بمزوّد API', f'تعذّر فحص حالة الطلب #{order.id} لدى المزوّد {provider.name}. قد يكون API متوقفاً أو الاتصال متعثراً. التفاصيل: {str(exc)[:240]}')
        except Exception:
            app.logger.exception('Could not notify admins about provider outage')


@app.route('/api/my_orders/status')
@login_required
def my_orders_status_api():
    orders = Order.query.filter_by(user_id=current_user().id).order_by(Order.id.desc()).limit(100).all()
    for order in orders:
        refresh_api_order_status(order)
    return jsonify({'orders': [{'id': order.id, 'status': order.status, 'delivery': order.delivery_details, 'status_note': order.status_note or ''} for order in orders]})


@app.route('/my_orders')
@login_required
def my_orders():
    orders = Order.query.filter_by(user_id=current_user().id).order_by(Order.id.desc()).all()
    for order in orders:
        refresh_api_order_status(order)
    return render_template('page_my_orders.html', orders=orders)


@app.route('/coupon/preview/<int:service_id>', methods=['POST'])
@login_required
def preview_coupon(service_id):
    """Validate a coupon and calculate the exact preview price without consuming it."""
    service = Service.query.get_or_404(service_id)
    user = current_user()
    if not service.is_available:
        return jsonify({'valid': False, 'message': 'هذه الخدمة غير متوفرة حالياً.'}), 400
    code = (request.form.get('coupon_code') or '').strip().upper()
    try:
        quantity = int(request.form.get('quantity') or service.min_quantity or 1)
    except (TypeError, ValueError):
        quantity = 0
    if service.service_type in ('manual', 'smm_fixed', 'smm_fixed_input', 'digital_no_fields'):
        public_total = float(service.price or 0)
        base_total = service_price_for(user, service) or 0
    else:
        minimum = service.min_quantity or 1
        maximum = service.max_quantity or 10000
        if quantity < minimum or quantity > maximum:
            return jsonify({'valid': False, 'message': f'الكمية يجب أن تكون بين {minimum} و{maximum}.'}), 400
        public_rate = service.price_per_1000 or service.price or 0
        merchant_rate = service_price_for(user, service, quantity_rate=True)
        public_total = float(public_rate or 0) * quantity / 1000
        base_total = (merchant_rate or 0) * quantity / 1000
    base_total = max(0.0, float(base_total))
    public_total = max(0.0, float(public_total))
    campaign_pct = campaign_discount_for(user, service)
    if campaign_pct:
        base_total = max(0.0, base_total * (1.0 - campaign_pct / 100.0))
    product_pct = min(100.0, max(0.0, float(service.discount_percent or 0))) if service.discount_active else 0.0
    if product_pct:
        base_total = max(0.0, base_total * (1.0 - product_pct / 100.0))
    if not code:
        return jsonify({'valid': True, 'has_coupon': False, 'base': round(base_total, 2),
                        'discount': 0, 'total': round(base_total, 2), 'message': 'أدخل كود الخصم للتحقق منه.'})
    coupon = Coupon.query.filter_by(code=code).first()
    if (not coupon or not coupon.is_active
            or (coupon.max_uses and coupon.used_count >= coupon.max_uses)
            or (coupon.expires_at and coupon.expires_at <= datetime.utcnow())):
        return jsonify({'valid': False, 'message': 'كود الخصم غير صالح أو متوقف أو انتهت صلاحيته.'})
    merchant_access = CouponMerchantAccess.query.filter_by(coupon_id=coupon.id).all()
    service_access = CouponServiceAccess.query.filter_by(coupon_id=coupon.id).all()
    merchant_only = bool(merchant_access)
    if merchant_only:
        if not user.is_trusted_merchant or not any(x.user_id == user.id for x in merchant_access):
            return jsonify({'valid': False, 'message': 'هذا الكوبون مخصص لتاجر محدد ولا يمكن استخدامه بهذا الحساب.'})
        if not any(x.service_id == service.id for x in service_access):
            return jsonify({'valid': False, 'message': 'هذا الكوبون غير مخصص لهذا المنتج.'})
    elif user.is_trusted_merchant:
        return jsonify({'valid': False, 'message': 'حساب التاجر يمكنه استخدام كوبونات التجار المخصصة له فقط.'})
    previous_use = CouponUse.query.filter_by(coupon_id=coupon.id, user_id=user.id).first()
    if previous_use:
        return jsonify({'valid': False, 'message': 'استخدمت هذا الكود مسبقاً في حسابك. يمكن استخدامه مرة واحدة فقط.'})
    merchant_price_row = (CouponServiceAccess.query.filter_by(coupon_id=coupon.id, service_id=service.id).first() if merchant_only else None)
    if merchant_price_row and merchant_price_row.final_price is not None:
        if service.service_type in ('manual', 'smm_fixed', 'smm_fixed_input', 'digital_no_fields'):
            final_total = max(0.0, float(merchant_price_row.final_price))
        else:
            final_total = max(0.0, float(merchant_price_row.final_price) * quantity / 1000.0)
        discount = max(0.0, base_total - final_total)
        return jsonify({'valid': True, 'has_coupon': True, 'base': round(base_total, 2), 'discount': round(discount, 2), 'total': round(final_total, 2), 'saving_message': f'وفّرت ${discount:.2f} على هذا الطلب.', 'message': 'تم تطبيق سعر التاجر الخاص بهذا المنتج.'})
    discount = min(base_total, base_total * (coupon.discount_percent or 0) / 100 + (coupon.discount_fixed or 0))
    final_total = max(0.0, base_total - discount)
    return jsonify({'valid': True, 'has_coupon': True, 'base': round(base_total, 2),
                    'discount': round(discount, 2), 'total': round(final_total, 2),
                    'saving_message': f'وفّرت ${discount:.2f} على هذا الطلب.', 'message': 'كود الخصم فعّال وتم تطبيقه بنجاح.'})

@app.route('/order/<int:service_id>', methods=['POST'])
@login_required
def place_order(service_id):
    service = Service.query.get_or_404(service_id)
    user = current_user()
    if not service.is_available:
        flash('هذه الخدمة غير متوفرة حالياً.', 'error'); return redirect(url_for('product_page', service_id=service.id))
    try:
        configured_fields = json.loads(service.order_fields or '[]')
        if not isinstance(configured_fields, list): configured_fields = []
    except (TypeError, ValueError):
        configured_fields = []
    configured_fields = [str(x).strip() for x in configured_fields if str(x).strip()][:5]
    if configured_fields:
        submitted_fields = [(label, (request.form.get(f'order_field_{i}') or '').strip()) for i, label in enumerate(configured_fields)]
        missing_fields = [label for label, value in submitted_fields if not value]
        if missing_fields:
            flash('يرجى تعبئة جميع الخانات المطلوبة: ' + '، '.join(missing_fields), 'error')
            return redirect(url_for('product_page', service_id=service.id))
        link = '\\n'.join(f'{label}: {value}' for label, value in submitted_fields)[:1000]
    else:
        link = request.form.get('link','').strip()
    if service.service_type in ('manual', 'smm_fixed', 'smm_fixed_input', 'digital_no_fields'): 
        # منتجات السعر الثابت لا تتطلب كمية. يمكن تعطيل مدخلات العميل لمنتجات الأكواد والاشتراكات.
        quantity = 1
        if service.requires_customer_input and not link:
            flash('أدخل البيانات المطلوبة.', 'error'); return redirect(url_for('product_page', service_id=service.id))
        total = service_price_for(user, service)
    else:
        try: quantity = int(request.form.get('quantity', service.min_quantity or 1))
        except ValueError: quantity = 0
        minimum = service.min_quantity or 1
        maximum = service.max_quantity or 10000
        if service.requires_customer_input and not link:
            flash('أدخل الرابط أو البيانات المطلوبة.', 'error')
            return redirect(url_for('product_page', service_id=service.id))
        if quantity < minimum:
            flash(f'الكمية أقل من المطلوب. لازم تكون الكمية {minimum} على الأقل.', 'error')
            return redirect(url_for('product_page', service_id=service.id))
        if quantity > maximum:
            flash(f'الكمية أكبر من الحد المسموح. الحد الأقصى هو {maximum}.', 'error')
            return redirect(url_for('product_page', service_id=service.id))
        rate = service_price_for(user, service, quantity_rate=True)
        total = rate * quantity / 1000
    # Campaign discount is server-calculated and applies only to its selected audience/products.
    campaign_pct = campaign_discount_for(user, service)
    if campaign_pct:
        total = max(0.0, float(total or 0) * (1.0 - campaign_pct / 100.0))
    product_pct = min(100.0, max(0.0, float(service.discount_percent or 0))) if service.discount_active else 0.0
    if product_pct:
        total = max(0.0, float(total or 0) * (1.0 - product_pct / 100.0))
    # Merchant accounts receive their preconfigured merchant price automatically; campaign discounts are applied above.
    # Merchant coupons are an additional discount on the calculated merchant price.
    coupon_code = (request.form.get('coupon_code') or '').strip().upper()
    applied_coupon = None
    discount = 0.0
    if coupon_code:
        candidate_coupon = Coupon.query.filter_by(code=coupon_code, is_active=True).first()
        coupon_invalid = (
            not candidate_coupon
            or (candidate_coupon.max_uses and candidate_coupon.used_count >= candidate_coupon.max_uses)
            or (candidate_coupon.expires_at and candidate_coupon.expires_at <= datetime.utcnow())
        )
        # Re-check audience and selected products on the server at checkout.
        if not coupon_invalid:
            merchant_access = CouponMerchantAccess.query.filter_by(coupon_id=candidate_coupon.id).all()
            service_access = CouponServiceAccess.query.filter_by(coupon_id=candidate_coupon.id).all()
            if merchant_access:
                coupon_invalid = (not user.is_trusted_merchant
                    or not any(x.user_id == user.id for x in merchant_access)
                    or not any(x.service_id == service.id for x in service_access))
            elif user.is_trusted_merchant:
                coupon_invalid = True
        if not coupon_invalid and CouponUse.query.filter_by(coupon_id=candidate_coupon.id, user_id=user.id).first():
            coupon_invalid = True
        if coupon_invalid:
            app.logger.info('Invalid coupon ignored at checkout for user_id=%s; proceeding at base price', user.id)
            applied_coupon = None
            discount = 0.0
        else:
            applied_coupon = candidate_coupon
            merchant_price_row = (CouponServiceAccess.query.filter_by(coupon_id=candidate_coupon.id, service_id=service.id).first() if user.is_trusted_merchant else None)
            if merchant_price_row and merchant_price_row.final_price is not None:
                target_total = float(merchant_price_row.final_price or 0)
                if service.service_type not in ('manual', 'smm_fixed', 'smm_fixed_input', 'digital_no_fields'):
                    target_total = target_total * quantity / 1000.0
                discount = max(0.0, total - target_total)
                total = max(0.0, target_total)
            else:
                discount = min(total, total * (applied_coupon.discount_percent or 0) / 100 + (applied_coupon.discount_fixed or 0))
                total = max(0.0, total - discount)
    if user.balance_usd < total:
        flash('رصيدك غير كافٍ. يرجى شحن المحفظة أولاً.', 'error'); return redirect(url_for('deposit'))
    provider_order_id = ''
    provider_order_uuid = ''
    if service.service_type in ('smm', 'smm_fixed', 'smm_fixed_input'):
        if service.service_type in ('smm_fixed', 'smm_fixed_input'):
            quantity = 1
        provider = SMMProvider.query.filter_by(id=service.api_provider_id, is_active=True).first() if service.api_provider_id else None
        if not provider or not service.api_service_id:
            reason = 'المزوّد غير مربوط أو متوقف أو لا يوجد رقم خدمة صالح.'
            user.balance_usd -= total
            order = Order(user_id=user.id, service_id=service.id, service_name=service.name,
                link=link, quantity=quantity, total_price=total, status='تنفيذ يدوي عاجل',
                provider_order_id='', status_note='تحويل تلقائي لليدوي: ' + reason)
            db.session.add(order); db.session.flush()
            if applied_coupon:
                applied_coupon.used_count = (applied_coupon.used_count or 0) + 1
                db.session.add(CouponUse(coupon_id=applied_coupon.id, user_id=user.id, order_id=order.id, discount=discount))
            notify_admins(f'🚨 تنفيذ يدوي عاجل - الطلب #{order.id}',
                f'**هذا الطلب وصلني لازم حوّله يدوي وبسرعة**\nرقم الطلب: #{order.id}\nالعميل: {user.username} (ID: {user.id})\nالمنتج: {service.name}\nالبيانات: {link}\nالقيمة: ${format_money(total)}\nالسبب: {reason}',
                url_for('admin_orders_page'))
            db.session.commit()
            flash('تعذر التنفيذ التلقائي، تم تحويل طلبك للإدارة للتنفيذ اليدوي.', 'success')
            return redirect(url_for('my_orders'))
        try:
            # SMM providers commonly expect application/x-www-form-urlencoded.
            # requests encodes the data dict accordingly; do not send JSON and form data together.
            if provider.api_protocol == 'serva':
                serva_payload = {'action': 'add', 'service': str(service.api_service_id),
                    'idempotency_key': f'ynova-order-{user.id}-{uuid.uuid4()}'}
                if link:
                    serva_payload['link'] = link
                api_result = serva_api_request(provider, serva_payload, timeout=40)
                remote_id = api_result.get('order') if isinstance(api_result, dict) else None
                if isinstance(api_result, dict) and api_result.get('test'):
                    raise ValueError('تم استخدام مفتاح التجربة؛ لا يمكن اعتماد طلب حقيقي.')
            elif provider.api_protocol == 'gh_store':
                try:
                    package_data = json.loads(next((x.package_json for x in SMMCatalogService.query.filter_by(provider_id=provider.id, service_code=str(service.api_service_id)).limit(1)), '{}') or '{}')
                except (TypeError, ValueError):
                    package_data = {}
                package = package_data.get('package') or {}
                raw_fields = package.get('fields') or []
                submitted = {}
                for i, field_def in enumerate(raw_fields):
                    label_obj = field_def.get('label', {}) if isinstance(field_def, dict) else {}
                    label = label_obj.get('ar') or label_obj.get('en') or field_def.get('key', '')
                    key = str(field_def.get('key') or '')
                    value = ''
                    for line in (link or '').splitlines():
                        if ':' in line:
                            k, v = line.split(':', 1)
                            if k.strip() in (str(label), key):
                                value = v.strip(); break
                    if field_def.get('required') and not value:
                        raise ValueError('بيانات الباقة المطلوبة غير مكتملة.')
                    if value:
                        if field_def.get('pattern') and not re.fullmatch(str(field_def['pattern']), value):
                            raise ValueError('صيغة أحد الحقول غير صحيحة.')
                        submitted[key] = value
                qty = int(quantity) if package.get('maxQuantity', 1) > 1 else 1
                amount_mode = package.get('amount') is not None
                gh_payload = {'packageId': str(service.api_service_id), 'fields': submitted}
                if amount_mode:
                    # In GH Store, amount is the requested number of units; package.amount
                    # only marks that this package uses amount-based purchasing.
                    gh_payload['amount'] = qty
                else:
                    gh_payload['quantity'] = qty
                gh_reference = f'ynova-{user.id}-{uuid.uuid4().hex}'
                api_result = gh_store_request(provider, 'POST', 'orders', gh_payload, timeout=40, reference=gh_reference)
                gh_body = gh_unwrap(api_result, 'order')
                remote_id = gh_body.get('id') or gh_body.get('number') if isinstance(gh_body, dict) else None
                if not remote_id:
                    raise ValueError('GH Store لم يرجع رقم الطلب.')
            elif provider.api_protocol == 'samacard':
                provider_order_uuid = str(uuid.uuid4())
                sama_meta = samacard_product_metadata(provider, service.api_service_id)
                allowed_quantities = samacard_allowed_quantities(sama_meta)
                if allowed_quantities and int(quantity) not in allowed_quantities:
                    raise ValueError('الكمية غير مسموحة لهذا المنتج لدى SamaCard. الكميات المتاحة: ' + ', '.join(map(str, allowed_quantities[:30])))
                sama_payload = samacard_order_parameters(provider, service, link, quantity, provider_order_uuid)
                api_result = samacard_request(provider, 'GET', f'client/api/newOrder/{service.api_service_id}/params',
                    params=sama_payload, timeout=40)
                body = api_result.get('data', api_result) if isinstance(api_result, dict) else {}
                remote_id = body.get('order_id', body.get('id', body.get('order'))) if isinstance(body, dict) else None
                if isinstance(body, dict) and str(body.get('status', '')).lower() in ('reject', 'failed', 'error'):
                    raise ValueError('SamaCard رفض الطلب.')
            elif provider.api_protocol == 'alwan_store':
                alwan_payload = {'qty': int(quantity), 'order_uuid': str(uuid.uuid4())}
                if link:
                    alwan_payload['playerId'] = link
                api_result = alwan_store_request(provider, 'POST', f'client/api/newOrder/{service.api_service_id}/params/',
                    alwan_payload, timeout=35)
                body = api_result.get('data', api_result) if isinstance(api_result, dict) else {}
                remote_id = body.get('order_id', body.get('id', body.get('order'))) if isinstance(body, dict) else None
                if isinstance(body, dict) and str(body.get('status', '')).lower() == 'reject':
                    raise ValueError('علوان ستور رفض الطلب.')
            elif provider.api_protocol == 'syria_market':
                api_result = syria_market_request(provider, 'POST', 'orders', {
                    'product_id': str(service.api_service_id), 'qty': int(quantity),
                    'params': {'playerId': link}
                }, timeout=35)
                body = api_result.get('data', api_result) if isinstance(api_result, dict) else {}
                remote_id = body.get('order_id', body.get('id', body.get('order'))) if isinstance(body, dict) else None
            else:
                response = requests.post(provider.api_url, data={
                    'key': reveal_api_key(provider.api_key), 'action': 'add',
                    'service': str(service.api_service_id), 'link': link, 'quantity': str(quantity)},
                    headers={'Content-Type': 'application/x-www-form-urlencoded'}, timeout=30)
                response.raise_for_status(); api_result = response.json()
                if not isinstance(api_result, dict) or api_result.get('error'):
                    raise ValueError(str(api_result.get('error') or 'استجابة غير متوقعة من مزوّد الخدمة.'))
                remote_id = api_result.get('order')
            if remote_id in (None, ''): raise ValueError('لم يرجع المزوّد رقم الطلب.')
            provider_order_id = str(remote_id)
        except Exception as exc:
            provider_label = provider.name if provider else f'المزوّد #{service.api_provider_id or "غير محدد"}'
            reason = str(exc)[:280]
            # Keep SamaCard's actual HTTP response for diagnosis. A generic requests
            # HTTPError only says "500 Server Error" and hides the provider's message.
            if provider and provider.api_protocol == 'samacard':
                failed_response = getattr(exc, 'response', None)
                if failed_response is not None:
                    raw_provider_body = (getattr(failed_response, 'text', '') or '')[:1800]
                    app.logger.error(
                        'SamaCard newOrder HTTP failure: status=%s url=%s order_uuid=%s response_body=%r',
                        getattr(failed_response, 'status_code', 'unknown'),
                        getattr(failed_response, 'url', 'unknown'),
                        provider_order_uuid or 'not-created', raw_provider_body)
                    reason = (f'HTTP {getattr(failed_response, "status_code", "?")}: ' +
                              (raw_provider_body.strip() or str(exc)))[:900]
                else:
                    app.logger.error('SamaCard newOrder client/parsing failure: order_uuid=%s error=%r',
                                     provider_order_uuid or 'not-created', str(exc)[:900])
            app.logger.warning('SMM provider order failed; queueing manual fulfillment: %s', reason[:900])
            # A documented business rejection (notably code 107) is definitive:
            # do not debit the customer and do not create a misleading pending/manual order.
            if provider and provider.api_protocol == 'samacard' and 'code=107' in reason:
                if 'once_per_account' in reason:
                    message = 'هذا المنتج لدى سما كارد مسموح مرة واحدة لكل حساب لعبة أو أن مستوى الحساب لا يسمح به. لم يتم خصم رصيدك.'
                elif 'code_invalid' in reason:
                    message = 'كود الدفع المرسل غير صالح لدى سما كارد. لم يتم خصم رصيدك.'
                elif 'code_used' in reason:
                    message = 'كود الدفع مستخدم مسبقاً لدى سما كارد. لم يتم خصم رصيدك.'
                else:
                    message = 'سما كارد رفض بيانات الحساب أو مدخلات الطلب (107). لم يتم خصم رصيدك. تحقق من Player ID والحقول المطلوبة وشروط المنتج.'
                flash(message, 'error')
                return redirect(url_for('my_orders'))
            # A timeout/unknown 5xx is ambiguous: verify by the exact UUID before retry/manual handling.
            if provider and provider.api_protocol == 'samacard' and provider_order_uuid:
                try:
                    found = samacard_find_order_by_uuid(provider, provider_order_uuid)
                except Exception as check_exc:
                    found = None
                    app.logger.warning('SamaCard UUID verification pending for order_uuid=%s: %s', provider_order_uuid, check_exc)
                if found:
                    remote_id = found.get('order_id') or found.get('id') or found.get('order')
                    if remote_id not in (None, ''):
                        provider_order_id = str(remote_id)
                        api_result = {'data': found}
                    else:
                        # A matching UUID is evidence the order exists, even if no numeric ID is returned.
                        provider_order_id = 'uuid:' + provider_order_uuid
                        api_result = {'data': found}
                else:
                    user.balance_usd -= total
                    order = Order(user_id=user.id, service_id=service.id, service_name=service.name,
                        link=link, quantity=quantity, total_price=total, status='قيد التحقق من سما كارد',
                        provider_order_id='', provider_order_uuid=provider_order_uuid,
                        status_note='لم تصل استجابة إنشاء الطلب بوضوح؛ يجري التحقق من SamaCard باستخدام order_uuid قبل أي إعادة إرسال.')
                    db.session.add(order); db.session.flush()
                    if applied_coupon:
                        applied_coupon.used_count = (applied_coupon.used_count or 0) + 1
                        db.session.add(CouponUse(coupon_id=applied_coupon.id, user_id=user.id, order_id=order.id, discount=discount))
                    notify_admins(f'طلب سما كارد قيد التحقق #{order.id}',
                        f'الطلب #{order.id} لم يتلقَّ استجابة حاسمة من SamaCard.\n'
                        f'UUID: {provider_order_uuid}\n'
                        f'الخدمة: {service.name} | Service ID: {service.api_service_id}\n'
                        f'الكمية: {quantity}\n'
                        f'تشخيص رد المزود: {reason[:900]}\n'
                        'لا تعِد الشحن قبل مراجعة حالة UUID لدى المزود.',
                        url_for('admin_orders_page'))
                    db.session.commit()
                    flash('طلبك قيد التحقق لدى مزوّد الخدمة. لا تعِد إرساله الآن لتجنب تكرار الشحن.', 'success')
                    return redirect(url_for('my_orders'))
            if not provider_order_id:
                user.balance_usd -= total
                order = Order(user_id=user.id, service_id=service.id, service_name=service.name,
                    link=link, quantity=quantity, total_price=total, status='تنفيذ يدوي عاجل',
                    provider_order_id='', status_note=f'تحويل تلقائي لليدوي بعد فشل API ({provider_label}): {reason}')
                db.session.add(order); db.session.flush()
                if applied_coupon:
                    applied_coupon.used_count = (applied_coupon.used_count or 0) + 1
                    db.session.add(CouponUse(coupon_id=applied_coupon.id, user_id=user.id, order_id=order.id, discount=discount))
                notify_admins(f'🚨🚨 طلب يحتاج تنفيذ يدوي فوراً #{order.id}',
                    f'**هذا الطلب وصلني، لازم حوّله يدوي وبسرعة.**\nرقم الطلب: #{order.id}\nالعميل: {user.username} (ID: {user.id})\nالمنتج: {service.name}\nبيانات الشحن: {link}\nالكمية: {quantity}\nالقيمة: ${format_money(total)}\nالمزوّد: {provider_label}\nسبب التحويل: {reason}\nيرجى التحقق من لوحة المزود قبل التنفيذ إذا كان الخطأ بسبب انتهاء مهلة الاتصال، لتجنب الشحن المكرر.',
                    url_for('admin_orders_page'))
                db.session.commit()
                flash('تعذر الشحن التلقائي، تم تسجيل طلبك وتحويله للإدارة للتنفيذ اليدوي.', 'success')
                return redirect(url_for('my_orders'))
    user.balance_usd -= total
    initial_delivery = ''
    if service.service_type in ('smm', 'smm_fixed', 'smm_fixed_input') and provider and isinstance(api_result, dict):
        if provider.api_protocol == 'gh_store':
            body = gh_unwrap(api_result, 'order')
            if isinstance(body, dict) and body.get('delivery'):
                initial_delivery = json.dumps(body.get('delivery'), ensure_ascii=False)[:10000]
        elif provider.api_protocol == 'serva':
            initial_delivery = str(api_result.get('delivery') or '')
        elif provider.api_protocol in ('alwan_store', 'samacard'):
            body = api_result.get('data', api_result)
            replay = body.get('replay_api') if isinstance(body, dict) else None
            if replay:
                initial_delivery = json.dumps(replay, ensure_ascii=False, indent=2)[:10000]
    order = Order(user_id=user.id, service_id=service.id, service_name=service.name, link=link, quantity=quantity, total_price=total, status=('قيد التنفيذ' if service.service_type in ('smm', 'smm_fixed', 'smm_fixed_input') else 'قيد المراجعة'), provider_order_id=provider_order_id, provider_order_uuid=provider_order_uuid, delivery_details=initial_delivery)
    db.session.add(order); db.session.flush()
    if applied_coupon:
        applied_coupon.used_count = (applied_coupon.used_count or 0) + 1
        db.session.add(CouponUse(coupon_id=applied_coupon.id, user_id=user.id, order_id=order.id, discount=discount))
    try:
        db.session.commit()
    except Exception as commit_error:
        db.session.rollback()
        app.logger.warning('Order commit failed, possibly duplicate coupon redemption: %s', commit_error)
        flash('لم يكتمل الطلب بسبب استخدام الكود في طلب آخر أو تعارض متزامن. حدّث الصفحة وتحقق من طلباتك.', 'error')
        return redirect(url_for('my_orders'))
    order_kind = 'تلقائي عبر API' if service.service_type in ('smm', 'smm_fixed', 'smm_fixed_input') else ('يدوي' if service.service_type == 'manual' else 'طلب خدمة')
    notify_admins(f'طلب جديد {order_kind} #{order.id}', f'المستخدم {user.username} (#{user.id}) أرسل طلب {service.name} بقيمة ${format_money(total)}. الحالة: {order.status}.', url_for('admin'))
    db.session.commit()
    flash('تم إرسال طلبك بنجاح.', 'success'); return redirect(url_for('my_orders'))

@app.errorhandler(413)
def uploaded_file_too_large(error):
    flash('حجم الملف كبير جداً. الحد الأقصى لإرسال الطلب هو 2 ميغابايت، وحجم صورة الإشعار 1 ميغابايت.', 'error')
    return redirect(url_for('deposit'))


@app.route('/deposit', methods=['GET','POST'])
def deposit():
    payments = PaymentMethod.query.order_by(PaymentMethod.id.desc()).all()
    if request.method == 'POST':
        if not session.get('user_id'): return redirect(url_for('login'))
        try: entered_amount = float(request.form.get('amount', '0'))
        except (TypeError, ValueError): entered_amount = 0
        currency = (session.get('store_currency') or 'USD').upper()
        try: rate = float(get_site_setting('syp_per_usd', '0') or 0)
        except (TypeError, ValueError): rate = 0.0
        if currency == 'SYP':
            if rate <= 0:
                flash('سعر صرف الليرة غير مضبوط حالياً. اختر الدولار أو راجع الإدارة.', 'error')
                return redirect(url_for('deposit'))
            amount = (entered_amount * 1000) / rate
        else:
            amount = entered_amount
        if entered_amount <= 0 or amount <= 0:
            flash('أدخل مبلغاً صحيحاً.', 'error')
        else:
            payment_id = request.form.get('payment_method_id', type=int)
            selected_payment = PaymentMethod.query.get(payment_id) if payment_id else None
            if not selected_payment:
                flash('اختر طريقة الدفع المناسبة قبل إرسال الطلب.', 'error')
                return redirect(url_for('deposit'))
            try:
                proof_image = save_deposit_proof_image('proof_image')
            except ValueError as exc:
                flash(str(exc), 'error')
                return redirect(url_for('deposit'))
            deposit_request = DepositRequest(
                user_id=current_user().id,
                amount=amount,
                proof=request.form.get('proof', '').strip(),
                proof_image=proof_image,
                payment_method_name=selected_payment.name
            )
            db.session.add(deposit_request)
            db.session.commit()
            entered_label = f'{format_syp_short(entered_amount * 1000)} ل.س' if currency == 'SYP' else f'${format_money(entered_amount)}'
            notify_admins(f'طلب شحن رصيد جديد #{deposit_request.id}', f'المستخدم {current_user().username} (#{current_user().id}) طلب شحن بقيمة {entered_label} (ما يعادل ${format_money(amount)} محاسبياً) عبر {selected_payment.name}.', url_for('admin_deposits_page'))
            db.session.commit()
            flash('تم إرسال طلب الشحن للمراجعة.', 'success')
            return redirect(url_for('deposit'))
    user = current_user() if session.get('user_id') else None
    my_deposits = DepositRequest.query.filter_by(user_id=user.id).order_by(DepositRequest.id.desc()).all() if user else []
    return render_template('page_deposit.html', payments=payments, my_deposits=my_deposits, agents=Agent.query.order_by(Agent.id.desc()).all())

@app.route('/agents')
def agents(): return render_template('page_agents.html', agents=Agent.query.order_by(Agent.id.desc()).all())

@app.route('/partners')
def partners():
    active_partners = StorePartner.query.filter_by(is_active=True).order_by(StorePartner.sort_order.asc(), StorePartner.id.desc()).all()
    return render_template('page_partners.html', partners=active_partners)

@app.route('/admin/partners/create', methods=['POST'])
@admin_required
def create_store_partner():
    name = (request.form.get('name') or '').strip()
    phone = (request.form.get('phone') or '').strip()
    contact_url = (request.form.get('contact_url') or '').strip()
    description = (request.form.get('description') or '').strip()
    sort_order = request.form.get('sort_order', type=int) or 0
    if not name:
        flash('أدخل اسم العميل المميز.', 'error')
        return redirect(url_for('admin') + '#partners-center')
    if contact_url and not contact_url.startswith(('https://', 'http://', 'tel:')):
        flash('رابط التواصل يجب أن يبدأ بـ https:// أو http:// أو tel:.', 'error')
        return redirect(url_for('admin') + '#partners-center')
    try:
        logo_url = save_uploaded_image('logo')
        if not logo_url:
            flash('ارفع شعار الشريك قبل الحفظ.', 'error')
            return redirect(url_for('admin') + '#partners-center')
    except ValueError as exc:
        flash(str(exc), 'error')
        return redirect(url_for('admin') + '#partners-center')
    partner = StorePartner(name=name, logo_url=logo_url, phone=phone,
                           contact_url=contact_url, description=description, sort_order=sort_order)
    db.session.add(partner)
    db.session.commit()
    flash('تمت إضافة العميل المميز.', 'success')
    return redirect(url_for('admin') + '#partners-center')

@app.route('/admin/partners/<int:partner_id>/update', methods=['POST'])
@admin_required
def update_store_partner(partner_id):
    partner = db.session.get(StorePartner, partner_id)
    if not partner:
        flash('العميل المميز غير موجود.', 'error')
        return redirect(url_for('admin') + '#partners-center')
    name = (request.form.get('name') or '').strip()
    contact_url = (request.form.get('contact_url') or '').strip()
    if not name:
        flash('أدخل اسم العميل المميز.', 'error')
        return redirect(url_for('admin') + '#partners-center')
    if contact_url and not contact_url.startswith(('https://', 'http://', 'tel:')):
        flash('رابط التواصل يجب أن يبدأ بـ https:// أو http:// أو tel:.', 'error')
        return redirect(url_for('admin') + '#partners-center')
    try:
        uploaded_logo = save_uploaded_image('logo')
    except ValueError as exc:
        flash(str(exc), 'error')
        return redirect(url_for('admin') + '#partners-center')
    partner.name = name[:160]
    partner.phone = (request.form.get('phone') or '').strip()[:60]
    partner.contact_url = contact_url[:500]
    partner.description = (request.form.get('description') or '').strip()[:500]
    partner.sort_order = request.form.get('sort_order', type=int) or 0
    if uploaded_logo:
        partner.logo_url = uploaded_logo
    db.session.commit()
    flash('تم تحديث بيانات العميل المميز.', 'success')
    return redirect(url_for('admin') + '#partners-center')


@app.route('/admin/partners/<int:partner_id>/delete', methods=['POST'])
@admin_required
def delete_store_partner(partner_id):
    partner = db.session.get(StorePartner, partner_id)
    if not partner:
        flash('العميل المميز غير موجود.', 'error')
    else:
        db.session.delete(partner)
        db.session.commit()
        flash('تم حذف العميل المميز.', 'success')
    return redirect(url_for('admin') + '#partners-center')

@app.route('/admin/social-links', methods=['POST'])
@admin_required
def admin_social_links():
    for platform in ('whatsapp', 'facebook', 'instagram'):
        value = request.form.get(platform, '').strip()
        username = request.form.get(platform + '_username', '').strip().lstrip('@')[:120]
        if value and (not value.startswith('https://') or len(value) > 500):
            flash('يجب أن يبدأ كل رابط بـ https:// وألا يتجاوز 500 حرف.', 'error')
            return redirect(url_for('admin'))
        item = SocialLink.query.filter_by(platform=platform).first()
        if not item:
            item = SocialLink(platform=platform)
            db.session.add(item)
        item.url = value
        item.username = username
    db.session.commit()
    flash('تم حفظ روابط التواصل الاجتماعي.', 'success')
    return redirect(url_for('admin'))

@app.route('/about')
def about():
    links = SocialLink.query.all()
    return render_template('page_about.html', social_links={x.platform:x.url for x in links}, social_usernames={x.platform:x.username for x in links})
def get_ai_assistant_config():
    return AIAssistantConfig.query.order_by(AIAssistantConfig.id.asc()).first()


def _validate_ai_endpoint(provider, endpoint):
    endpoint = (endpoint or '').strip()
    if provider == 'gemini':
        return 'https://generativelanguage.googleapis.com'  # Gemini endpoint is fixed; model is selected separately.
    if not endpoint:
        endpoint = 'https://api.openai.com/v1/chat/completions'
    parsed = urlparse(endpoint)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError('رابط API يجب أن يكون HTTPS صالحاً، دون بيانات دخول أو معاملات في الرابط.')
    host = parsed.hostname.lower().rstrip('.')
    if host in {'localhost', 'localhost.localdomain'} or host.endswith('.localhost') or host.endswith('.local'):
        raise ValueError('لا يمكن استخدام عنوان محلي لخدمة API.')
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)}
        if not addresses or any(not ipaddress.ip_address(addr).is_global for addr in addresses):
            raise ValueError('عنوان API يجب أن يشير إلى خادم عام على الإنترنت.')
    except socket.gaierror as exc:
        raise ValueError('تعذر التحقق من اسم خادم API.') from exc
    return endpoint.rstrip('/')


def _call_ai_provider(config, user_message, system_prompt=None, test_mode=False):
    api_key = reveal_api_key(config.encrypted_api_key)
    if not api_key:
        raise ValueError('لم يتم حفظ مفتاح API بعد.')
    model = (config.model or '').strip()
    if not model:
        raise ValueError('حدد اسم النموذج أولاً.')
    instructions = (system_prompt if system_prompt is not None else config.instructions) or 'أنت NOVA، مساعد متجر YNOVA STORE. أجب بالعربية بوضوح واختصار، ولا تخمّن معلومات الطلبات أو الرصيد.'
    if test_mode:
        user_message = 'أجب بكلمة واحدة فقط: OK'
    if config.provider == 'gemini':
        endpoint = f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent'
        response = requests.post(endpoint, params={'key': api_key}, json={
            'systemInstruction': {'parts': [{'text': instructions[:12000]}]},
            'contents': [{'role': 'user', 'parts': [{'text': user_message[:4000]}]}],
            'generationConfig': {'temperature': 0.4, 'maxOutputTokens': 900}
        }, timeout=(8, 30))
        payload = response.json() if response.content else {}
        if not response.ok:
            error = (payload.get('error') or {}).get('message') if isinstance(payload, dict) else ''
            raise ValueError(f'Gemini API رفض الطلب ({response.status_code}): {str(error or "تحقق من المفتاح واسم النموذج")[:300]}')
        candidates = payload.get('candidates') or []
        parts = (((candidates[0] or {}).get('content') or {}).get('parts') or []) if candidates else []
        answer = '\n'.join(str(part.get('text') or '') for part in parts if isinstance(part, dict)).strip()
    else:
        endpoint = _validate_ai_endpoint('openai', config.api_url)
        if not endpoint.endswith('/chat/completions'):
            endpoint = endpoint.rstrip('/') + '/chat/completions'
        response = requests.post(endpoint, headers={
            'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json', 'Accept': 'application/json'
        }, json={
            'model': model,
            'messages': [
                {'role': 'system', 'content': instructions[:12000]},
                {'role': 'user', 'content': user_message[:4000]}
            ],
            'temperature': 0.4,
            'max_tokens': 900
        }, timeout=(8, 30))
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if not response.ok:
            err = payload.get('error', {}) if isinstance(payload, dict) else {}
            detail = err.get('message') if isinstance(err, dict) else str(err)
            raise ValueError(f'خدمة API رفضت الطلب ({response.status_code}): {str(detail or "تحقق من المفتاح والرابط واسم النموذج")[:300]}')
        choices = payload.get('choices') or []
        answer = ''
        if choices:
            content = ((choices[0] or {}).get('message') or {}).get('content', '')
            if isinstance(content, list):
                answer = '\n'.join(str(x.get('text') or '') for x in content if isinstance(x, dict))
            else:
                answer = str(content or '')
        answer = answer.strip()
    if not answer:
        raise ValueError('وصل رد من API لكن لم يتضمن نصاً قابلاً للعرض.')
    return answer[:6000]


@app.route('/admin/ai-assistant/save', methods=['POST'])
@admin_required
def admin_ai_assistant_save():
    try:
        provider = (request.form.get('provider') or 'openai').strip().lower()
        if provider not in ('openai', 'gemini'):
            raise ValueError('نوع المزوّد غير مدعوم.')
        model = (request.form.get('model') or '').strip()[:160]
        if not model:
            raise ValueError('اكتب اسم النموذج.')
        api_url = _validate_ai_endpoint(provider, request.form.get('api_url', ''))
        if provider == 'gemini':
            api_url = 'https://generativelanguage.googleapis.com'
        instructions = (request.form.get('instructions') or '').strip()
        if len(instructions) > 12000:
            raise ValueError('التعليمات طويلة جداً؛ الحد الأقصى 12000 حرف.')
        config = get_ai_assistant_config()
        if not config:
            config = AIAssistantConfig()
            db.session.add(config)
        config.provider = provider
        config.model = model
        config.api_url = api_url
        config.instructions = instructions
        new_key = (request.form.get('api_key') or '').strip()
        if new_key:
            if len(new_key) > 1000:
                raise ValueError('مفتاح API أطول من الحد المسموح.')
            config.encrypted_api_key = protect_api_key(new_key)
        if request.form.get('clear_api_key') == '1':
            config.encrypted_api_key = ''
            config.is_enabled = False
        config.is_enabled = bool(config.encrypted_api_key) and request.form.get('is_enabled') == '1'
        db.session.commit()
        flash('تم حفظ إعدادات المساعد الذكي. المفتاح محفوظ بشكل مشفّر ولا يظهر كاملاً في اللوحة.', 'success')
    except Exception as exc:
        db.session.rollback()
        flash('تعذر حفظ إعدادات المساعد: ' + str(exc), 'error')
    return redirect(url_for('admin') + '#ai-assistant-center')


@app.route('/admin/ai-assistant/test', methods=['POST'])
@admin_required
def admin_ai_assistant_test():
    config = get_ai_assistant_config()
    if not config or not config.encrypted_api_key:
        flash('أدخل مفتاح API واحفظ الإعدادات أولاً ثم اختبر الاتصال.', 'error')
    else:
        try:
            answer = _call_ai_provider(config, 'اختبار اتصال سريع', test_mode=True)
            flash('نجح الاتصال بالمزوّد ' + ('Gemini' if config.provider == 'gemini' else 'OpenAI-compatible') + ' · النموذج: ' + config.model + ' · الرد: ' + answer[:80], 'success')
        except Exception as exc:
            app.logger.warning('AI provider test failed; provider details suppressed to protect credentials.')
            flash('فشل اختبار API: ' + str(exc)[:350], 'error')
    return redirect(url_for('admin') + '#ai-assistant-center')


@app.route('/ai_bot')
@login_required
def ai_bot(): return render_template('page_ai_bot.html', user_name=current_user().full_name or current_user().username)

@app.route('/api/ai_chat', methods=['POST'])
def ai_chat():
    """Knowledge-based NOVA assistant. Works without any external AI/API key."""
    if not session.get('user_id') or not db.session.get(User, session.get('user_id')):
        return jsonify(reply='انتهت جلسة تسجيل الدخول. سجّل الدخول مجدداً.'), 401
    user = db.session.get(User, session.get('user_id'))
    data = request.get_json(silent=True) or {}
    message = str(data.get('message', '')).strip()[:1000]
    if not message:
        return jsonify(reply='اكتب سؤالك أولاً.'), 400

    # When an API is configured and enabled, NOVA uses it. Store-specific facts
    # are supplied only for the signed-in customer; the old local assistant remains fallback.
    ai_config = get_ai_assistant_config()
    if ai_config and ai_config.is_enabled and ai_config.encrypted_api_key:
        try:
            normalized_message = message.lower().replace('أ', 'ا').replace('إ', 'ا').replace('آ', 'ا').replace('ى', 'ي')
            context_parts = ['معلومات المتجر: YNOVA STORE متجر خدمات رقمية وشحن ألعاب وحسابات.']
            if any(term in normalized_message for term in ['رصيد', 'محفظ', 'كم معي', 'كم عندي']):
                context_parts.append(f'الرصيد الحالي لهذا المستخدم المسجل فقط: ${format_money(user.balance_usd)}.')
            if any(term in normalized_message for term in ['طلباتي', 'طلب', 'حالة الطلب', 'وين طلبي', 'طلبي', 'تاخر']):
                recent_orders = Order.query.filter_by(user_id=user.id).order_by(Order.id.desc()).limit(5).all()
                order_context = '\n'.join(f'#{o.id}: {o.service_name} — {o.status}' for o in recent_orders) or 'لا توجد طلبات سابقة.'
                context_parts.append('أحدث طلبات هذا المستخدم المسجل فقط:\n' + order_context)
            if any(term in normalized_message for term in ['سعر', 'اسعار', 'خدمات', 'منتجات', 'متابع', 'لايك', 'مشاهد', 'انست', 'تيك', 'يوتيوب', 'تلغرام', 'فيس', 'العاب', 'ببجي', 'فري فاير']):
                services = Service.query.filter_by(is_available=True).order_by(Service.sort_order.asc(), Service.id.desc()).limit(15).all()
                service_context = '\n'.join(f'{x.name}: ${format_money(x.price)}' for x in services) or 'لا توجد خدمات متاحة حالياً.'
                context_parts.append('عينة الخدمات المتاحة وأسعارها:\n' + service_context)
            context_parts.append('قنوات الدعم: مؤسس الموقع 963952169815؛ الشحن 963984727823؛ الطلبات 963951287267.')
            context_parts.append('لا تطلب كلمات المرور أو مفاتيح API من العملاء، ولا تدّع تنفيذ إجراء أو تغيير رصيد أو حالة طلب.')
            store_context = '\n'.join(context_parts)
            prompt = (ai_config.instructions or 'أنت NOVA، مساعد YNOVA STORE. أجب بالعربية بوضوح واختصار، واستند إلى بيانات المتجر المقدمة فقط.') + '\n\n' + store_context
            reply = _call_ai_provider(ai_config, message, system_prompt=prompt)
            return jsonify(reply=reply)
        except Exception:
            app.logger.warning('Configured AI assistant request failed; provider details suppressed to protect credentials.')
            return jsonify(reply='المساعد الذكي غير قادر على الاتصال بالخدمة حالياً. جرّب بعد قليل أو تواصل مع الدعم.'), 502

    # Normalize common Arabic spelling variants to improve keyword matching.
    m = message.lower().replace('أ', 'ا').replace('إ', 'ا').replace('آ', 'ا').replace('ى', 'ي')
    contacts = (
        'للتواصل عبر واتساب:\n'
        '• مؤسس ومبرمج الموقع: 963952169815\n'
        '• دعم الشحن والإبلاغ عن مشكلة: 963984727823\n'
        '• الطلبات وتسريع الطلب أو الإبلاغ عن خطأ: 963951287267\n'
        'احفظ الرقم المناسب وافتح محادثة واتساب معه.'
    )

    if any(x in m for x in ['تواصل', 'اتواصل', 'واتساب', 'واتس', 'رقم', 'ارقام', 'المؤسس', 'مبرمج', 'الدعم', 'دعم', 'شكوى', 'مشكلة', 'خطا', 'ابلاغ']):
        if any(x in m for x in ['مؤسس', 'مبرمج', 'صاحب', 'ادارة', 'الاداره']):
            reply = 'للتواصل مع مؤسس ومبرمج الموقع عبر واتساب: 963952169815'
        elif any(x in m for x in ['شحن', 'ايداع', 'دفع', 'تحويل']):
            reply = 'لدعم الشحن والإبلاغ عن مشكلة في الشحن عبر واتساب: 963984727823'
        elif any(x in m for x in ['طلب', 'تسريع', 'تاخير', 'متاخر']):
            reply = 'للطلبات أو تسريع طلب أو الإبلاغ عن خطأ عبر واتساب: 963951287267'
        else:
            reply = contacts
    elif any(x in m for x in ['رصيدي', 'كم رصيد', 'رصيد حسابي', 'المحفظة', 'محفظتي']):
        reply = f'رصيدك الحالي هو ${format_money(user.balance_usd)}. لشحن المحفظة افتح قسم «شحن المحفظة»، اختر طريقة الدفع، وأرسل إثبات التحويل وانتظر مراجعة الإدارة.'
    elif any(x in m for x in ['اشعارات', 'الإشعارات', 'تنبيه', 'تنبيهات']):
        reply = 'تقدر تراجع آخر تحديثات حسابك من صفحة «الإشعارات» في القائمة الجانبية. إذا كان عندك طلب أو شحن قيد المراجعة، تابع حالته من الصفحة المخصصة له؛ وإذا ما ظهر التحديث تواصل مع الدعم.'
    elif any(x in m for x in ['شحن معلق', 'ايداع معلق', 'قيد المراجعة', 'اثبات التحويل', 'اثبات الدفع', 'الشحن ما وصل', 'الرصيد ما وصل']):
        reply = 'إذا أرسلت إثبات التحويل ولم يُضف الرصيد بعد، افتح صفحة «شحن المحفظة» وتأكد من حالة طلب الشحن. لا ترسل تحويلًا جديدًا قبل مراجعة الطلب الأول. لمشكلة الشحن تواصل عبر واتساب: 963984727823.'
    elif any(x in m for x in ['طلباتي', 'حالة الطلب', 'وين طلبي', 'طلبي', 'الطلبات']):
        orders = Order.query.filter_by(user_id=user.id).order_by(Order.id.desc()).limit(7).all()
        if orders:
            lines = [f'#{o.id} · {o.service_name} · الحالة: {o.status}' for o in orders]
            reply = 'هذه أحدث طلباتك المسجلة:\n' + '\n'.join(lines) + '\nللتفاصيل افتح صفحة «طلباتي». إذا أردت تسريع طلب تواصل مع 963951287267.'
        else:
            reply = 'لا توجد طلبات مسجلة في حسابك حالياً. افتح الأقسام، اختر الخدمة، ثم أرسل طلبك بعد التأكد من الرابط والكمية.'
    elif any(x in m for x in ['كيف اطلب', 'طريقة الطلب', 'اطلب خدمة', 'شراء', 'اشتري', 'طلب خدمة']):
        reply = 'لطلب خدمة: 1) افتح القسم المناسب. 2) اختر الخدمة أو المنتج. 3) اقرأ الوصف والحدود والسعر. 4) أدخل الرابط أو المعرّف والكمية المطلوبة. 5) راجع البيانات ثم أكد الطلب. تابع التنفيذ من صفحة «طلباتي». لا ترسل كلمة مرور حسابك لأي شخص.'
    elif any(x in m for x in ['شحن', 'دفع', 'تحويل', 'ايداع', 'كاش', 'اشحن']):
        methods = PaymentMethod.query.order_by(PaymentMethod.id.desc()).all()
        names = '، '.join(x.name for x in methods[:8]) if methods else 'راجع طرق الدفع الظاهرة في صفحة الشحن'
        reply = f'لشحن المحفظة افتح «شحن المحفظة»، اختر طريقة الدفع المتاحة ({names})، أدخل المبلغ وارفق إثبات التحويل. لا تعتبر المحفظة مشحونة حتى يظهر الرصيد بعد مراجعة الطلب. لمشاكل الشحن واتساب: 963984727823.'
    elif any(x in m for x in ['سعر', 'اسعار', 'خدمات', 'منتجات', 'متابع', 'لايك', 'مشاهد', 'انستغرام', 'انستا', 'تيك توك', 'يوتيوب', 'تلغرام', 'تليجرام', 'فيس', 'العاب', 'ببجي', 'فري فاير']):
        available = Service.query.filter_by(is_available=True).order_by(Service.sort_order.asc(), Service.id.desc()).limit(12).all()
        if available:
            lines = [f'• {x.name}: ${format_money(x.price)}' for x in available]
            reply = 'هذه عينة من الخدمات المتاحة حالياً وأسعارها بالدولار:\n' + '\n'.join(lines) + '\nقد تختلف التفاصيل والحدود حسب المنتج؛ افتح الخدمة لقراءة وصفها والسعر النهائي.'
        else:
            reply = 'لا تظهر خدمات متاحة حالياً. تحقق من الأقسام لاحقاً أو تواصل مع الدعم.'
    elif any(x in m for x in ['الغاء', 'الغاء الطلب', 'استرجاع', 'استرداد', 'تاخر', 'متاخر', 'ما وصل', 'لم يصل', 'فشل']):
        reply = 'إذا تأخر طلبك أو لم يصل، افتح «طلباتي» وتأكد من حالته ورقم الطلب. لا ترسل طلباً مكرراً قبل التحقق. للمتابعة أو طلب التسريع عبر واتساب: 963951287267.'
    elif any(x in m for x in ['كلمة المرور', 'كلمه المرور', 'باسورد', 'نسيت كلمة', 'نسيت كلمه', 'تغيير كلمة']):
        reply = 'يمكنك إدارة بيانات الدخول من صفحة «حسابي» ثم خيار تغيير كلمة المرور. إذا فقدت إمكانية الدخول، استخدم خيار استعادة الحساب إن كان متاحاً أو تواصل مع مؤسس الموقع: 963952169815. لا تشارك كلمة مرورك مع أحد.'
    elif any(x in m for x in ['حساب انستا', 'حساب انست', 'حسابات انستا', 'حسابات انست', 'شراء حساب', 'متجر الحسابات', 'حسابات رقمية']):
        reply = 'تجد الحسابات الرقمية المتاحة في «المتجر» من الشريط السفلي. افتح الحساب لقراءة الوصف والسعر، ثم اضغط شراء الآن. بعد إتمام الشراء ستظهر بيانات الدخول التي أضافها المتجر، مثل البريد وكلمة مروره واسم المستخدم وكلمة مروره إن كانت متوفرة. لا تشارك بيانات الحساب مع أي شخص.'
    elif any(x in m for x in ['حساب', 'تسجيل', 'انشاء حساب', 'انشاء', 'دخول', 'تسجيل الدخول']):
        reply = 'أنشئ حساباً من صفحة التسجيل باستخدام بيانات صحيحة، ثم سجّل الدخول لمتابعة الطلبات والمحفظة والإشعارات. من صفحة «حسابي» يمكنك تعديل بياناتك وتغيير كلمة المرور وتسجيل الخروج. حافظ على كلمة المرور ولا تشاركها مع أي شخص.'
    elif any(x in m for x in ['api', 'مفتاح', 'تاجر', 'طلب تاجر']):
        reply = 'طلبات التاجر وAPI تخضع لمراجعة الإدارة. افتح صفحة «حسابي» للوصول إلى أزرار طلب التاجر وطلب API، ثم أرسل البيانات المطلوبة وانتظر الموافقة.'
    elif any(x in m for x in ['مرحبا', 'السلام', 'اهلا', 'هاي', 'هلا', 'صباح', 'مساء']):
        reply = f'أهلاً {user.full_name or user.username} 👋 أنا مساعد YNOVA STORE. بقدر أساعدك بالطلبات والشحن والرصيد والخدمات والحساب والتواصل. اكتب سؤالك بشكل مباشر.'
    elif any(x in m for x in ['من نحن', 'عن الموقع', 'نوفا', 'nova store', 'ما هو الموقع']):
        reply = 'YNOVA STORE متجر للخدمات الرقمية وشحن الألعاب والحسابات والخدمات المرتبطة بمنصات التواصل. هدفنا تسهيل الطلب ومتابعته وتوفير قنوات واضحة للدعم. تفاصيل التواصل موجودة في صفحة «من نحن».'
    elif any(x in m for x in ['ضمان', 'النقصان', 'استرجاع', 'استرداد', 'سياسة', 'خصوصية', 'امان', 'امن', 'موثوق']):
        reply = 'تفاصيل الضمان والاسترجاع تختلف حسب الخدمة أو المنتج، لذلك راجع وصف الخدمة قبل تأكيد الطلب. لا تشارك كلمة مرور حسابك الشخصي مع أي جهة. إذا واجهت مشكلة في طلب قائم، تواصل مع دعم الطلبات عبر واتساب: 963951287267.'
    elif any(x in m for x in ['كيف استخدم', 'طريقة الاستخدام', 'كيف اشتغل', 'كيف يعمل', 'مساعدة', 'ساعدني', 'شو فيك', 'ماذا تستطيع']):
        reply = 'أنا مساعد YNOVA STORE بدون اتصال بخدمة AI خارجية. أقدر أساعدك بمعلومات المتجر، الخدمات والأسعار المتاحة، خطوات الطلب، رصيدك، الشحن، طلباتك، متجر الحسابات، الحساب وطرق التواصل. اكتب سؤالك أو اختر القسم الذي تحتاجه.'
    elif any(x in m for x in ['شكرا', 'يسلمو', 'مشكور', 'يعطيك العافية']):
        reply = 'العفو، بالخدمة دائماً 💙 إذا احتجت مساعدة بالطلب أو الشحن أو الحساب اكتبلي مباشرة.'
    else:
        reply = ('أنا مساعد YNOVA STORE وأعمل دون API خارجي، لذلك أجيب عن المعلومات المرتبطة بالمتجر وما أقدر أؤكد معلومات عامة لا أملك مصدراً لها. جرّب تسألني عن: طريقة الطلب، الخدمات والأسعار، رصيدك، الشحن، حالة طلباتك، حسابات إنستغرام، تغيير كلمة المرور أو أرقام التواصل.\n\n' + contacts)
    return jsonify(reply=reply)


@app.route('/support', methods=['GET', 'POST'])
@login_required
def support():
    user = current_user()
    ticket = get_or_create_single_support_ticket(user.id)
    db.session.commit()
    return redirect(url_for('support_ticket', ticket_id=ticket.id))


@app.route('/support/<int:ticket_id>', methods=['GET', 'POST'])
@login_required
def support_ticket(ticket_id):
    user = current_user()
    ticket = SupportTicket.query.get_or_404(ticket_id)
    if ticket.user_id != user.id and user.role != 'admin':
        abort(403)
    if request.method == 'POST':
        action = request.form.get('action', 'message')
        if action == 'transfer' and user.role != 'admin':
            ticket.status = 'بانتظار الموظف'
            ticket.updated_at = datetime.utcnow()
            notify_admins('طلب موظف للدعم', f'طلب {user.username} التحدث مع موظف في المحادثة #{ticket.id}.', url_for('admin_support_ticket', ticket_id=ticket.id))
            db.session.commit()
            flash('تم تحويل المحادثة إلى فريق الدعم، وستظهر لهم جميع الرسائل السابقة.', 'success')
            return redirect(url_for('support_ticket', ticket_id=ticket.id))
        content = request.form.get('message', '').strip()
        if not content:
            flash('اكتب رسالتك أولاً.', 'error')
        elif len(content) > 5000:
            flash('الرسالة طويلة جداً؛ الحد الأقصى 5000 حرف.', 'error')
        else:
            role = 'admin' if user.role == 'admin' else 'user'
            db.session.add(SupportMessage(ticket_id=ticket.id, sender_id=user.id, sender_role=role, content=content))
            ticket.updated_at = datetime.utcnow()
            if role == 'user':
                ticket.status = 'تم الرد بواسطة البوت'
                db.session.flush()
                bot_reply = ''
                ai_config = get_ai_assistant_config()
                if ai_config and ai_config.is_enabled and ai_config.encrypted_api_key:
                    try:
                        context = (ai_config.instructions or 'أنت مساعد خدمة عملاء YNOVA STORE. أجب بالعربية باختصار ووضوح. إذا لم تعرف الحل فاطلب تحويل المحادثة لموظف، ولا تخترع معلومات.')
                        context += '\n\nأنت داخل محادثة دعم رسمية. لا تدّع تنفيذ عمليات على حساب العميل. إذا كانت المشكلة تحتاج صلاحية إدارية فاطلب منه الضغط على زر التواصل مع الموظف.'
                        bot_reply = _call_ai_provider(ai_config, content, system_prompt=context)
                    except Exception:
                        app.logger.warning('Support bot AI call failed; details suppressed.')
                if not bot_reply:
                    bot_reply = 'وصلت رسالتك بنجاح. أنا مساعد YNOVA STORE، لكن لا أستطيع تأكيد حل هذه المشكلة تلقائياً حالياً. أرسل تفاصيل إضافية، أو اضغط «التواصل مع الموظف» لتحويل المحادثة إلى فريق الدعم مع الاحتفاظ بكل الرسائل.'
                db.session.add(SupportMessage(ticket_id=ticket.id, sender_id=user.id, sender_role='bot', content=bot_reply))
                notify_admins('رسالة جديدة في دعم المتجر', f'أرسل {user.username} رسالة في المحادثة #{ticket.id}.', url_for('admin_support_ticket', ticket_id=ticket.id))
            else:
                ticket.status = 'تم الرد'
                send_user_notification(ticket.user_id, 'تم الرد من الدعم', 'قام فريق YNOVA STORE بالرد على محادثتك.', url_for('support_ticket', ticket_id=ticket.id))
            db.session.commit()
            flash('تم إرسال الرد.', 'success')
            return redirect(url_for('admin_support_ticket' if user.role == 'admin' else 'support_ticket', ticket_id=ticket.id))
    return render_template('page_support_ticket.html', ticket=ticket, is_admin=(user.role == 'admin'))


@app.route('/admin/support')
@admin_required
def admin_support():
    user_ids = [row[0] for row in db.session.query(SupportTicket.user_id).distinct().all()]
    for uid in user_ids:
        get_or_create_single_support_ticket(uid)
    db.session.commit()
    tickets = SupportTicket.query.order_by(SupportTicket.updated_at.desc()).all()
    return render_template('page_admin_support.html', tickets=tickets)


@app.route('/admin/support/<int:ticket_id>', methods=['GET', 'POST'])
@admin_required
def admin_support_ticket(ticket_id):
    ticket = SupportTicket.query.get_or_404(ticket_id)
    if request.method == 'POST':
        action = request.form.get('action', 'reply')
        if action == 'close':
            ticket.status = 'مغلقة'
            ticket.updated_at = datetime.utcnow()
            db.session.commit()
            flash('تم إغلاق الشكوى.', 'success')
            return redirect(url_for('admin_support_ticket', ticket_id=ticket.id))
        if action == 'reopen':
            ticket.status = 'مفتوحة'
            ticket.updated_at = datetime.utcnow()
            db.session.commit()
            flash('تم إعادة فتح الشكوى.', 'success')
            return redirect(url_for('admin_support_ticket', ticket_id=ticket.id))
        content = request.form.get('message', '').strip()
        if not content:
            flash('اكتب الرد قبل الإرسال.', 'error')
        elif len(content) > 5000:
            flash('الرسالة طويلة جداً؛ الحد الأقصى 5000 حرف.', 'error')
        else:
            admin_user = current_user()
            db.session.add(SupportMessage(ticket_id=ticket.id, sender_id=admin_user.id, sender_role='admin', content=content))
            ticket.status = 'تم الرد'
            ticket.updated_at = datetime.utcnow()
            send_user_notification(ticket.user_id, 'تم الرد من الدعم', 'قام فريق YNOVA STORE بالرد على محادثتك.', url_for('support_ticket', ticket_id=ticket.id))
            db.session.commit()
            flash('تم إرسال الرد للمستخدم.', 'success')
            return redirect(url_for('admin_support_ticket', ticket_id=ticket.id))
    return render_template('page_support_ticket.html', ticket=ticket, is_admin=True)


@app.route('/notifications')
@login_required
def notifications_page():
    items = Notification.query.filter_by(user_id=current_user().id).order_by(Notification.created_at.desc()).limit(100).all()
    return render_template('page_notifications.html', notifications=items, vapid_public_key=os.environ.get('VAPID_PUBLIC_KEY', ''), is_admin=(current_user().role == 'admin'))


@app.route('/notifications/read/<int:notification_id>', methods=['POST'])
@login_required
def notification_read(notification_id):
    item = Notification.query.filter_by(id=notification_id, user_id=current_user().id).first_or_404()
    item.is_read = True
    db.session.commit()
    return redirect(item.url or url_for('notifications_page'))


@app.route('/api/push/subscribe', methods=['POST'])
@login_required
def push_subscribe():
    data = request.get_json(silent=True) or {}
    sub = data.get('subscription') or {}
    keys = sub.get('keys') or {}
    endpoint, p256dh, auth = sub.get('endpoint'), keys.get('p256dh'), keys.get('auth')
    if not all(isinstance(v, str) and v for v in (endpoint, p256dh, auth)):
        return jsonify(ok=False, error='بيانات الاشتراك غير مكتملة'), 400
    existing = PushSubscription.query.filter_by(endpoint=endpoint).first()
    if existing:
        existing.user_id, existing.p256dh, existing.auth = current_user().id, p256dh, auth
    else:
        db.session.add(PushSubscription(user_id=current_user().id, endpoint=endpoint, p256dh=p256dh, auth=auth))
    db.session.commit()
    return jsonify(ok=True)


@app.route('/sw.js')
def service_worker():
    from flask import Response
    js = "self.addEventListener('push', function(event) { let data = {}; try { data = event.data.json(); } catch (e) { data = {title: 'YNOVA STORE', body: event.data ? event.data.text() : 'لديك إشعار جديد'}; } event.waitUntil(self.registration.showNotification(data.title || 'YNOVA STORE', {body: data.body || '', data: {url: data.url || '/notifications'}})); }); self.addEventListener('notificationclick', function(event) { event.notification.close(); const url = event.notification.data && event.notification.data.url ? event.notification.data.url : '/notifications'; event.waitUntil(clients.matchAll({type: 'window', includeUncontrolled: true}).then(function(list) { for (const client of list) { if ('focus' in client) { client.navigate(url); return client.focus(); } } return clients.openWindow(url); })); });"
    return Response(js, mimetype='application/javascript', headers={'Service-Worker-Allowed': '/'})


@app.route('/admin/accounts')
@admin_required
def admin_accounts():
    account_lookup_id = request.args.get('account_id', type=int)
    account_lookup = db.session.get(User, account_lookup_id) if account_lookup_id else None
    return render_template('page_admin_accounts.html', account_lookup=account_lookup, account_lookup_id=account_lookup_id, social_links={x.platform:x.url for x in SocialLink.query.all()})


@app.route('/profile/social-reward', methods=['POST'])
@login_required
def submit_social_reward():
    user = current_user()
    proof_note = (request.form.get('proof') or '').strip()[:500]
    try:
        proof_images = [save_deposit_proof_image(f'proof_image_{i}') for i in range(1, 4)]
    except ValueError as exc:
        proof_images = []
        flash(str(exc), 'error')
    else:
        if len(proof_images) != 3 or not all(proof_images):
            flash('ارفق صورة إثبات مستقلة لكل صفحة من الصفحات الثلاث.', 'error')
        elif SocialRewardRequest.query.filter_by(user_id=user.id, status='approved').first():
            flash('سبق قبول إثبات المتابعة لهذا الحساب. المكافأة تُمنح مرة واحدة فقط.', 'warning')
        elif SocialRewardRequest.query.filter_by(user_id=user.id, status='pending').first():
            flash('لديك طلب إثبات قيد المراجعة بالفعل.', 'warning')
        else:
            # Store three proof images in the existing text column; legacy single-image requests remain readable.
            req = SocialRewardRequest(user_id=user.id, proof='\n---YNOVA-PROOF---\n'.join(proof_images) + ('\nملاحظة: ' + proof_note if proof_note else ''))
            db.session.add(req); db.session.commit()
            notify_admins('طلب نقاط متابعة صفحات', f'المستخدم @{user.username} أرسل صورة إثبات متابعة الصفحات. الطلب #{req.id}.', '/admin/social-rewards')
            db.session.commit(); flash('تم إرسال صورة الإثبات. ستضاف 15 نقطة بعد مراجعة الإدارة والموافقة.', 'success')
    return redirect(url_for('profile'))

@app.route('/admin/social-rewards')
@admin_required
def admin_social_rewards():
    requests_list = SocialRewardRequest.query.order_by(SocialRewardRequest.created_at.desc()).all()
    return render_template('page_admin_social_rewards.html', requests_list=requests_list)

@app.route('/admin/social-rewards/<int:req_id>', methods=['POST'])
@admin_required
def review_social_reward(req_id):
    req = SocialRewardRequest.query.get_or_404(req_id)
    action = request.form.get('action')
    if req.status != 'pending':
        flash('تمت معالجة هذا الطلب مسبقاً.', 'warning')
    elif action == 'approve':
        req.status = 'approved'; req.reviewed_at = datetime.utcnow()
        req.user.loyalty_points = (req.user.loyalty_points or 0) + 15
        send_user_notification(req.user_id, 'تم قبول إثبات المتابعة', 'تمت إضافة 15 نقطة إلى حسابك.', '/profile')
        db.session.commit(); flash('تم قبول الإثبات وإضافة 15 نقطة.', 'success')
    elif action == 'reject':
        req.status = 'rejected'; req.reviewed_at = datetime.utcnow(); req.admin_note = (request.form.get('note') or 'لم يتم قبول الإثبات.')[:500]
        send_user_notification(req.user_id, 'تعذر قبول إثبات المتابعة', req.admin_note, '/profile')
        db.session.commit(); flash('تم رفض الإثبات.', 'success')
    return redirect(url_for('admin_social_rewards'))

@app.route('/profile/redeem-points', methods=['POST'])
@login_required
def redeem_loyalty_points():
    user = current_user()
    points = user.loyalty_points or 0
    if points < 100:
        flash('تحتاج إلى 100 نقطة على الأقل لتحويلها إلى دولار واحد.', 'error')
    else:
        dollars = points // 100
        user.loyalty_points -= dollars * 100
        user.balance_usd = (user.balance_usd or 0) + dollars
        db.session.add(WalletTransaction(user_id=user.id, admin_id=user.id, transaction_type='loyalty', amount=float(dollars), reason=f'استبدال {dollars*100} نقطة ولاء'))
        db.session.commit()
        send_user_notification(user.id, 'تم استبدال نقاط المكافآت', f'تمت إضافة ${dollars} إلى رصيدك.', '/profile')
        flash(f'تم تحويل {dollars*100} نقطة إلى ${dollars}.', 'success')
    return redirect(url_for('profile'))

@app.route('/admin/notifications/broadcast', methods=['POST'])
@admin_required
def admin_broadcast_notification():
    title = (request.form.get('title') or '').strip()[:160]
    message = (request.form.get('message') or '').strip()[:500]
    if not title or not message:
        flash('اكتب عنوان الإشعار ومحتواه.', 'error')
    else:
        users = User.query.filter(User.is_banned.is_(False)).all()
        for recipient in users:
            db.session.add(Notification(user_id=recipient.id, title=title, message=message, url='/notifications'))
        db.session.commit()
        flash(f'تم إرسال الإشعار إلى {len(users)} حساب.', 'success')
    return redirect(url_for('admin'))

@app.route('/admin/campaigns/create', methods=['POST'])
@admin_required
def create_store_campaign():
    try:
        title = (request.form.get('title') or '').strip()[:180]
        message = (request.form.get('message') or '').strip()[:500]
        banner_text = (request.form.get('banner_text') or '').strip()[:240]
        percent = max(0.0, min(100.0, float(request.form.get('discount_percent') or 0)))
        audience = request.form.get('audience', 'all')
        if audience not in ('all', 'merchants', 'customers'):
            audience = 'all'
        animation = request.form.get('animation', 'glow')
        if animation not in ('none', 'glow', 'pulse', 'shine', 'confetti', 'snow'):
            animation = 'glow'
        layout_style = request.form.get('layout_style', 'event')
        if layout_style not in ('strip', 'event', 'full'):
            layout_style = 'event'
        def safe_color(value, fallback):
            value = (value or '').strip()
            return value if re.fullmatch(r'#[0-9a-fA-F]{6}', value) else fallback
        def parse_dt(value):
            value = (value or '').strip()
            return datetime.fromisoformat(value).replace(tzinfo=ZoneInfo('Europe/Istanbul')).astimezone(timezone.utc).replace(tzinfo=None) if value else None
        starts_at = parse_dt(request.form.get('starts_at'))
        ends_at = parse_dt(request.form.get('ends_at'))
        if not title:
            raise ValueError('اكتب اسم المناسبة أو العرض.')
        if starts_at and ends_at and ends_at <= starts_at:
            raise ValueError('وقت نهاية العرض يجب أن يكون بعد وقت بدايته.')
        product_ids = [str(int(x)) for x in request.form.getlist('product_ids') if str(x).isdigit()]
        image_url = save_campaign_banner_image('banner_image')
        campaign = StoreCampaign(title=title, message=message, banner_text=banner_text,
            background_color=safe_color(request.form.get('background_color'), '#101b35'),
            text_color=safe_color(request.form.get('text_color'), '#ffffff'),
            accent_color=safe_color(request.form.get('accent_color'), '#f5c542'),
            image_url=image_url, animation=animation, layout_style=layout_style,
            discount_percent=percent, audience=audience, product_ids=json.dumps(product_ids),
            starts_at=starts_at, ends_at=ends_at, is_active=(request.form.get('is_active') == '1'))
        db.session.add(campaign); db.session.commit()
        flash('تم إنشاء المناسبة والعرض وحفظ إعداداته.', 'success')
    except Exception as exc:
        db.session.rollback(); flash(str(exc) or 'تعذر إنشاء العرض.', 'error')
    return redirect(url_for('admin') + '#campaign-center')


@app.route('/admin/campaigns/<int:campaign_id>/update', methods=['POST'])
@admin_required
def update_store_campaign(campaign_id):
    campaign = StoreCampaign.query.get_or_404(campaign_id)
    try:
        title = (request.form.get('title') or '').strip()[:180]
        if not title:
            raise ValueError('اسم المناسبة مطلوب.')
        percent = max(0.0, min(100.0, float(request.form.get('discount_percent') or 0)))
        audience = request.form.get('audience', 'all')
        if audience not in ('all', 'merchants', 'customers'): audience = 'all'
        animation = request.form.get('animation', 'glow')
        if animation not in ('none', 'glow', 'pulse', 'shine', 'confetti', 'snow'): animation = 'glow'
        layout_style = request.form.get('layout_style', 'event')
        if layout_style not in ('strip', 'event', 'full'): layout_style = 'event'
        def safe_color(value, fallback):
            value = (value or '').strip()
            return value if re.fullmatch(r'#[0-9a-fA-F]{6}', value) else fallback
        def parse_dt(value):
            value = (value or '').strip()
            return datetime.fromisoformat(value).replace(tzinfo=ZoneInfo('Europe/Istanbul')).astimezone(timezone.utc).replace(tzinfo=None) if value else None
        starts_at, ends_at = parse_dt(request.form.get('starts_at')), parse_dt(request.form.get('ends_at'))
        if starts_at and ends_at and ends_at <= starts_at: raise ValueError('وقت نهاية العرض يجب أن يكون بعد بدايته.')
        campaign.title = title
        campaign.banner_text = (request.form.get('banner_text') or '').strip()[:240]
        campaign.message = (request.form.get('message') or '').strip()[:500]
        campaign.discount_percent = percent
        campaign.audience = audience
        campaign.animation = animation
        campaign.layout_style = layout_style
        campaign.background_color = safe_color(request.form.get('background_color'), campaign.background_color)
        campaign.text_color = safe_color(request.form.get('text_color'), campaign.text_color)
        campaign.accent_color = safe_color(request.form.get('accent_color'), campaign.accent_color)
        campaign.starts_at, campaign.ends_at = starts_at, ends_at
        campaign.product_ids = json.dumps([str(int(x)) for x in request.form.getlist('product_ids') if str(x).isdigit()])
        new_image = save_campaign_banner_image('banner_image')
        if new_image: campaign.image_url = new_image
        db.session.commit(); flash('تم تحديث المناسبة والعرض.', 'success')
    except Exception as exc:
        db.session.rollback(); flash(str(exc) or 'تعذر تحديث العرض.', 'error')
    return redirect(url_for('admin') + '#campaign-center')


@app.route('/admin/campaigns/<int:campaign_id>/toggle', methods=['POST'])
@admin_required
def toggle_store_campaign(campaign_id):
    campaign = StoreCampaign.query.get_or_404(campaign_id)
    campaign.is_active = not campaign.is_active
    db.session.commit()
    flash('تم تحديث حالة العرض.', 'success')
    return redirect(url_for('admin') + '#campaign-center')


@app.route('/admin/campaigns/<int:campaign_id>/delete', methods=['POST'])
@admin_required
def delete_store_campaign(campaign_id):
    campaign = StoreCampaign.query.get_or_404(campaign_id)
    db.session.delete(campaign); db.session.commit()
    flash('تم حذف العرض.', 'success')
    return redirect(url_for('admin') + '#campaign-center')


@app.route('/admin/coupons/create', methods=['POST'])
@admin_required
def create_coupon():
    code = (request.form.get('code') or '').strip().upper()
    try:
        percent = max(0.0, min(100.0, float(request.form.get('discount_percent') or 0)))
        fixed = max(0.0, float(request.form.get('discount_fixed') or 0))
        max_uses = max(0, int(request.form.get('max_uses') or 0))
    except (TypeError, ValueError):
        flash('تحقق من قيم الكوبون.', 'error')
        return redirect(url_for('admin_coupons_page'))

    merchant_id_raw = (request.form.get('merchant_user_id') or '').strip()
    merchant = None
    if merchant_id_raw:
        if not merchant_id_raw.isdigit():
            flash('أدخل رقم حساب التاجر الداخلي بشكل صحيح.', 'error')
            return redirect(url_for('admin_coupons_page'))
        merchant = User.query.filter_by(id=int(merchant_id_raw), is_trusted_merchant=True).first()
        if not merchant:
            flash('لم يتم العثور على تاجر معتمد بهذا الرقم الداخلي.', 'error')
            return redirect(url_for('admin_coupons_page'))

    if not code or ((percent <= 0 and fixed <= 0) and not merchant) or Coupon.query.filter_by(code=code).first():
        flash('أدخل كوداً جديداً وخصماً صحيحاً، أو حدد تاجر وأسعار المنتجات.', 'error')
        return redirect(url_for('admin_coupons_page'))

    expires = None
    expiry = (request.form.get('expires_at') or '').strip()
    if expiry:
        try:
            expires = datetime.strptime(expiry, '%Y-%m-%d') + timedelta(days=1)
        except ValueError:
            flash('تاريخ انتهاء الكوبون غير صحيح.', 'error')
            return redirect(url_for('admin_coupons_page'))

    selected_ids = {int(x) for x in request.form.getlist('service_ids') if str(x).isdigit()}
    if merchant and not selected_ids:
        flash('حدد المنتجات التي يسمح لهذا التاجر باستخدام الكوبون عليها.', 'error')
        return redirect(url_for('admin_coupons_page'))

    service_rows = []
    if merchant:
        for service_id in selected_ids:
            service = db.session.get(Service, service_id)
            if not service:
                flash('أحد المنتجات المحددة غير موجود. حدّث الصفحة وحاول مجدداً.', 'error')
                return redirect(url_for('admin_coupons_page'))
            raw_price = (request.form.get(f'merchant_final_price_{service_id}') or '').strip()
            try:
                final_price = float(raw_price)
            except (TypeError, ValueError):
                final_price = -1
            if not math.isfinite(final_price) or final_price < 0:
                flash(f'أدخل السعر النهائي الصحيح للمنتج: {service.name}.', 'error')
                return redirect(url_for('admin_coupons_page'))
            service_rows.append((service, final_price))

    coupon = Coupon(code=code, discount_percent=percent, discount_fixed=fixed,
                    max_uses=max_uses, expires_at=expires)
    db.session.add(coupon)
    db.session.flush()
    if merchant:
        db.session.add(CouponMerchantAccess(coupon_id=coupon.id, user_id=merchant.id))
        for service, final_price in service_rows:
            db.session.add(CouponServiceAccess(coupon_id=coupon.id, service_id=service.id,
                                               final_price=final_price))
    db.session.commit()
    flash('تم إنشاء كوبون الخصم.' + (' الخاص بالتاجر المحدد بالرقم الداخلي والمنتجات المختارة.' if merchant else ''),
          'success')
    return redirect(url_for('admin_coupons_page'))

@app.route('/admin/coupons/<int:coupon_id>/toggle', methods=['POST'])
@admin_required
def toggle_coupon(coupon_id):
    coupon = Coupon.query.get_or_404(coupon_id); coupon.is_active = not coupon.is_active
    db.session.commit(); flash('تم تحديث حالة الكوبون.', 'success'); return redirect(url_for('admin_coupons_page'))

@app.route('/order/<int:order_id>/review', methods=['POST'])
@login_required
def review_order(order_id):
    order = Order.query.filter_by(id=order_id, user_id=current_user().id).first_or_404()
    if order.status != 'مكتمل':
        flash('يمكن تقييم الطلب بعد اكتماله فقط.', 'error'); return redirect(url_for('my_orders'))
    if ServiceReview.query.filter_by(order_id=order.id).first():
        flash('سبق أن قيّمت هذا الطلب.', 'info'); return redirect(url_for('my_orders'))
    try: rating = int(request.form.get('rating', 5))
    except ValueError: rating = 5
    rating = max(1, min(5, rating))
    comment = (request.form.get('comment') or '').strip()[:500]
    db.session.add(ServiceReview(order_id=order.id, user_id=current_user().id, rating=rating, comment=comment))
    db.session.commit(); flash('شكراً لتقييمك!', 'success'); return redirect(url_for('my_orders'))

@app.route('/admin/analytics')
@admin_required
def admin_analytics():
    today = datetime.utcnow().date()
    orders = Order.query.all()
    completed = [o for o in orders if o.status == 'مكتمل']
    today_orders = [o for o in orders if o.created_at and o.created_at.date() == today]
    return render_template('page_admin_analytics.html', total_orders=len(orders), today_orders=len(today_orders), completed_count=len(completed),
        revenue=sum(float(o.total_price or 0) for o in completed), pending_count=sum(1 for o in orders if o.status not in ('مكتمل','مرفوض','تم استرداد المبلغ')),
        users_count=User.query.filter_by(role='user').count(), reviews=ServiceReview.query.order_by(ServiceReview.id.desc()).limit(30).all(),
        coupons=Coupon.query.order_by(Coupon.id.desc()).all(), trusted_merchants=User.query.filter_by(is_trusted_merchant=True).order_by(User.id.asc()).all(), partners=StorePartner.query.order_by(StorePartner.sort_order.asc(), StorePartner.id.desc()).all(), coupon_uses=CouponUse.query.order_by(CouponUse.created_at.desc()).all(), coupon_discount_total=(db.session.query(db.func.coalesce(db.func.sum(CouponUse.discount), 0)).scalar() or 0), providers=SMMProvider.query.order_by(SMMProvider.id.desc()).all(),
        service_counts= db.session.query(Service.name, db.func.count(Order.id)).outerjoin(Order, Order.service_id == Service.id).group_by(Service.id).order_by(db.func.count(Order.id).desc()).limit(10).all())

@app.route('/admin/site-settings', methods=['POST'])
@admin_required
def update_site_settings():
    theme = (request.form.get('default_theme') or 'dark').strip().lower()
    if theme not in ('dark', 'light'):
        theme = 'dark'
    setting = SiteSetting.query.filter_by(key='default_theme').first()
    if setting is None:
        setting = SiteSetting(key='default_theme', value=theme)
        db.session.add(setting)
    else:
        setting.value = theme
    db.session.commit()
    flash('تم حفظ المظهر الافتراضي للموقع.', 'success')
    return redirect(url_for('admin') + '#site-appearance')


@app.route('/admin/wallet')
@admin_required
def admin_wallet_page():
    return render_template('page_admin_wallet.html', employee_send_balance_enabled=(get_site_setting('employee_send_balance_enabled', '0') == '1'))

@app.route('/admin/deposits')
@admin_required
def admin_deposits_page():
    deposits = DepositRequest.query.order_by(DepositRequest.id.desc()).limit(200).all()
    return render_template('page_admin_deposits.html', deposits=deposits)

@app.route('/admin/backup')
@admin_required
def admin_backup_page():
    return render_template('page_admin_backup.html', maintenance_enabled=(get_site_setting('maintenance_mode', '0') == '1'))


def _set_backup_maintenance(enabled):
    row = SiteSetting.query.filter_by(key='maintenance_mode').first()
    if row is None:
        row = SiteSetting(key='maintenance_mode', value='1' if enabled else '0')
        db.session.add(row)
    else:
        row.value = '1' if enabled else '0'
    db.session.commit()


@app.route('/admin/backup/maintenance/toggle', methods=['POST'])
@admin_required
def toggle_backup_maintenance():
    enabled = request.form.get('enabled') == '1'
    # A manual choice becomes the state to preserve after the next backup/restore.
    session.pop('backup_maintenance_previous', None)
    _set_backup_maintenance(enabled)
    flash('تم تفعيل وضع الصيانة يدوياً. المتجر مخفي عن الزوار ويمكنك متابعة العمل من لوحة الإدارة.' if enabled else 'تم إيقاف وضع الصيانة وعودة المتجر للعمل.', 'success')
    return redirect(url_for('admin_backup_page'))


@app.route('/admin/backup/maintenance/start', methods=['POST'])
@admin_required
def start_backup_maintenance():
    # Remember the site's original state for this admin session. The backup flow
    # restores it automatically after download or restore, including failures.
    if 'backup_maintenance_previous' not in session:
        session['backup_maintenance_previous'] = get_site_setting('maintenance_mode', '0') == '1'
    _set_backup_maintenance(True)
    return jsonify({'ok': True, 'message': 'تم تفعيل وضع الصيانة مؤقتاً لحماية البيانات أثناء النسخ.'})

@app.route('/admin/coupons')
@admin_required
def admin_coupons_page():
    return render_template('page_admin_coupons.html', coupons=Coupon.query.order_by(Coupon.id.desc()).all(), trusted_merchants=User.query.filter_by(is_trusted_merchant=True).order_by(User.id.asc()).all(), services=Service.query.order_by(Service.sort_order.asc(), Service.id.desc()).all(), coupon_uses=CouponUse.query.order_by(CouponUse.created_at.desc()).all(), coupon_discount_total=(db.session.query(db.func.coalesce(db.func.sum(CouponUse.discount), 0)).scalar() or 0), merchant_coupon_ids={x.coupon_id for x in CouponMerchantAccess.query.all()})

@app.route('/currency/set', methods=['POST'])
def set_store_currency():
    currency = (request.form.get('currency') or 'USD').upper()
    if currency not in ('USD', 'SYP'):
        currency = 'USD'
    try:
        rate = float(get_site_setting('syp_per_usd', '0') or 0)
    except (TypeError, ValueError):
        rate = 0
    if currency == 'SYP' and rate <= 0:
        flash('لم تحدد الإدارة سعر صرف الليرة بعد. سيتم عرض الأسعار بالدولار حالياً.', 'info')
        currency = 'USD'
    session['store_currency'] = currency
    return redirect(request.referrer or url_for('index'))


@app.route('/admin/currency-rate', methods=['POST'])
@admin_required
def admin_currency_rate():
    rate = request.form.get('syp_per_usd', type=float)
    if rate is None or rate <= 0 or rate > 100000000:
        flash('أدخل سعر صرف صحيحاً: عدد الليرات السورية مقابل دولار واحد.', 'error')
    else:
        set_site_setting('syp_per_usd', f'{rate:.4f}'.rstrip('0').rstrip('.'))
        flash('تم حفظ سعر صرف الدولار مقابل الليرة السورية بنجاح.', 'success')
    return redirect(url_for('admin'))


@app.route('/admin')
@admin_required
def admin():
    return render_template('page_admin.html')


@app.route('/admin/catalog')
@app.route('/admin/catalog/manage')
@app.route('/admin/catalog/products')
@app.route('/admin/catalog/categories')
@admin_required
def admin_catalog_page():
    account_lookup_id = request.args.get('account_id', type=int)
    account_lookup = db.session.get(User, account_lookup_id) if account_lookup_id else None
    all_categories = Category.query.all()
    ordered_categories = sorted(all_categories, key=lambda item: (0 if item.parent_id is None else item.parent_id, item.sort_order or 0, item.id))
    links = SocialLink.query.all()
    # Keep the dashboard lightweight: only seven recent orders are loaded here.
    recent_orders = Order.query.order_by(Order.id.desc()).limit(7).all()
    return render_template('page_admin_catalog.html', catalog_view=('products' if request.path.endswith('/products') else ('categories' if request.path.endswith('/categories') else 'manage')), employees=User.query.filter_by(role='employee').order_by(User.id.desc()).all(), orders=recent_orders, verification_requests=VerificationRequest.query.filter_by(status='pending').all(), categories=all_categories, ordered_categories=ordered_categories, services=Service.query.order_by(Service.sort_order.asc(), Service.id.desc()).all(), deposits=DepositRequest.query.filter_by(status='قيد المراجعة').order_by(DepositRequest.id.desc()).all(), payment_methods=PaymentMethod.query.order_by(PaymentMethod.id.desc()).all(), agents=Agent.query.order_by(Agent.id.desc()).all(), sms_number_providers=SMSNumberProvider.query.order_by(SMSNumberProvider.id.desc()).all(), smm_providers=SMMProvider.query.order_by(SMMProvider.id.desc()).all(), smm_catalog_services=SMMCatalogService.query.order_by(SMMCatalogService.name.asc()).all(), support_count=SupportTicket.query.filter(SupportTicket.status != 'مغلقة').count(), account_lookup=account_lookup, account_lookup_id=account_lookup_id, social_links={x.platform:x.url for x in links}, social_usernames={x.platform:x.username for x in links}, coupons=Coupon.query.order_by(Coupon.id.desc()).all(), trusted_merchants=User.query.filter_by(is_trusted_merchant=True).order_by(User.id.asc()).all(), coupon_uses=CouponUse.query.order_by(CouponUse.created_at.desc()).all(), coupon_discount_total=(db.session.query(db.func.coalesce(db.func.sum(CouponUse.discount), 0)).scalar() or 0), campaigns=StoreCampaign.query.order_by(StoreCampaign.id.desc()).all(), merchant_coupon_ids={x.coupon_id for x in CouponMerchantAccess.query.all()}, ai_config=get_ai_assistant_config(), maintenance_enabled=(get_site_setting('maintenance_mode', '0') == '1'), partners=StorePartner.query.order_by(StorePartner.sort_order.asc(), StorePartner.id.desc()).all(), featured_service_ids=set(json.loads(get_site_setting('featured_service_ids', '[]') or '[]')) if get_site_setting('featured_service_ids', '[]') else set())


@app.route('/admin/orders')
@admin_required
def admin_orders_page():
    page = max(1, request.args.get('page', 1, type=int) or 1)
    per_page = 25
    query = Order.query.order_by(Order.id.desc())
    total_orders = query.count()
    pages = max(1, (total_orders + per_page - 1) // per_page)
    page = min(page, pages)
    orders = query.offset((page - 1) * per_page).limit(per_page).all()
    return render_template('page_admin_orders.html', orders=orders, page=page, pages=pages, total_orders=total_orders)


@app.route('/admin/orders/status')
@admin_required
def admin_orders_status_api():
    # Cycle through every active provider order in small batches, so old pending orders are not starved.
    after_id = max(0, request.args.get('after_id', default=0, type=int) or 0)
    active_query = (Order.query.join(Service, Order.service_id == Service.id)
        .filter(Order.provider_order_id != '', Order.admin_status_override.is_(False),
                Service.service_type.in_(('smm', 'smm_fixed', 'smm_fixed_input')),
                Order.status.notin_(('مكتمل', 'تم استرداد المبلغ', 'مرفوض'))))
    active_api_orders = active_query.filter(Order.id > after_id).order_by(Order.id.asc()).limit(10).all()
    next_cursor = active_api_orders[-1].id if len(active_api_orders) == 10 else 0
    if not active_api_orders and after_id:
        active_api_orders = active_query.order_by(Order.id.asc()).limit(10).all()
        next_cursor = active_api_orders[-1].id if len(active_api_orders) == 10 else 0
    for order in active_api_orders:
        refresh_api_order_status(order)
    return jsonify(next_cursor=next_cursor, orders=[{'id': order.id, 'status': order.status, 'refunded': bool(order.refunded),
                            'status_note': order.status_note or '', 'admin_status_override': bool(order.admin_status_override)}
                           for order in active_api_orders])


@app.route('/employee')
@login_required
@employee_required
def employee_dashboard():
    recent_orders = Order.query.order_by(Order.id.desc()).all()
    can_send_balance = get_site_setting('employee_send_balance_enabled', '0') == '1'
    return render_template('page_employee_dashboard.html',
        can_send_balance=can_send_balance,
        tickets=SupportTicket.query.order_by(SupportTicket.updated_at.desc()).all(),
        merchant_requests=MerchantApplication.query.filter_by(status='pending').order_by(MerchantApplication.id.desc()).all(),
        verification_requests=VerificationRequest.query.filter_by(status='pending').order_by(VerificationRequest.id.desc()).all(),
        orders=recent_orders)

@app.route('/employee/send_balance', methods=['POST'])
@login_required
@employee_required
def employee_send_balance():
    staff = current_user()
    if staff.role != 'employee' or get_site_setting('employee_send_balance_enabled', '0') != '1':
        abort(403)
    user_id = request.form.get('user_id', type=int)
    amount = request.form.get('amount', type=float)
    reason = request.form.get('reason', '').strip()
    target = User.query.filter_by(id=user_id).with_for_update().first() if user_id else None
    if not target or target.role in ('admin', 'employee'):
        flash('لم يتم العثور على حساب عميل صالح بهذا المعرف.', 'error')
    elif amount is None or not math.isfinite(amount) or amount <= 0 or round(amount, 2) != amount:
        flash('أدخل مبلغاً صحيحاً أكبر من صفر وبحد أقصى منزلتين عشريتين.', 'error')
    elif not reason:
        flash('اكتب سبب إرسال المبلغ ليصل ضمن إشعار العميل.', 'error')
    else:
        target.balance_usd = round((target.balance_usd or 0) + amount, 2)
        db.session.add(WalletTransaction(user_id=target.id, admin_id=staff.id, transaction_type='deposit', amount=amount, reason=('إرسال رصيد بواسطة المدير: ' + reason)[:500]))
        send_user_notification(target.id, 'تم إضافة رصيد إلى محفظتك', f'تم إضافة ${format_money(amount)} إلى رصيدك. السبب: {reason[:300]}', url_for('profile'))
        db.session.commit()
        flash(f'تم إرسال ${format_money(amount)} إلى حساب #{target.id}.', 'success')
    return redirect(url_for('employee_dashboard'))

@app.route('/admin/employee_balance_permission', methods=['POST'])
@admin_required
def admin_employee_balance_permission():
    enabled = request.form.get('enabled') == '1'
    set_site_setting('employee_send_balance_enabled', '1' if enabled else '0')
    flash('تم تفعيل صلاحية إرسال الرصيد للمديرين.' if enabled else 'تم إيقاف صلاحية إرسال الرصيد عن المديرين.', 'success')
    return redirect(url_for('admin_wallet_page'))

@app.route('/employee/support/<int:ticket_id>', methods=['POST'])
@login_required
@employee_required
def employee_reply(ticket_id):
    ticket = SupportTicket.query.get_or_404(ticket_id)
    content = request.form.get('message','').strip()
    if not content or len(content) > 5000:
        flash('اكتب رداً صحيحاً لا يتجاوز 5000 حرفاً.', 'error')
    else:
        db.session.add(SupportMessage(ticket_id=ticket.id, sender_id=current_user().id, sender_role='admin', content=content))
        ticket.status='تم الرد'; ticket.updated_at=datetime.utcnow()
        send_user_notification(ticket.user_id, 'تم الرد من الدعم', 'قام فريق YNOVA STORE بالرد على محادثتك.', url_for('support_ticket', ticket_id=ticket.id))
        db.session.commit(); flash('تم إرسال الرد للعميل.', 'success')
    return redirect(url_for('employee_dashboard'))

@app.route('/employee/merchant/<int:req_id>', methods=['POST'])
@login_required
@employee_required
def employee_merchant(req_id):
    req=MerchantApplication.query.get_or_404(req_id)
    if req.status != 'pending':
        flash('تمت معالجة هذا الطلب مسبقاً.', 'warning')
        return redirect(url_for('employee_dashboard'))
    action=request.form.get('action')
    if action == 'approve':
        req.status='approved'; req.user.is_trusted_merchant=True
        req.weekly_bonus=0.0; req.last_bonus_at=datetime.utcnow()
        send_user_notification(req.user_id,'تم قبول طلب التاجر','تم توثيق حسابك كتاجر في YNOVA STORE.',url_for('profile'))
    elif action == 'reject':
        req.status='rejected'
        send_user_notification(req.user_id,'تم رفض طلب التاجر','يمكنك التواصل مع الدعم لمعرفة التفاصيل.',url_for('support'))
    else:
        flash('إجراء غير صالح.', 'error'); return redirect(url_for('employee_dashboard'))
    db.session.commit(); flash('تم تحديث طلب التاجر.', 'success')
    return redirect(url_for('employee_dashboard'))

@app.route('/employee/verification/<int:req_id>', methods=['POST'])
@login_required
@employee_required
def employee_verification(req_id):
    req = VerificationRequest.query.get_or_404(req_id)
    if req.status != 'pending':
        flash('تمت معالجة طلب التوثيق مسبقاً.', 'warning')
        return redirect(url_for('employee_dashboard'))
    action = request.form.get('action')
    if action == 'approve':
        req.user.is_verified = True
        req.status = 'approved'
        req.rejection_reason = ''
        send_user_notification(req.user_id, 'تم توثيق حسابك', 'تمت الموافقة على طلب التوثيق.', url_for('profile'))
    elif action == 'reject':
        reason = request.form.get('reject_reason', '').strip()[:500]
        if not reason:
            flash('اكتب سبب الرفض.', 'error')
            return redirect(url_for('employee_dashboard'))
        req.status = 'rejected'
        req.rejection_reason = reason
        send_user_notification(req.user_id, 'تعذر توثيق حسابك', reason, url_for('verification'))
    else:
        flash('إجراء غير صالح.', 'error')
        return redirect(url_for('employee_dashboard'))
    db.session.commit()
    flash('تم تحديث طلب التوثيق.', 'success')
    return redirect(url_for('employee_dashboard'))

@app.route('/account-banned/<int:user_id>', methods=['GET'])
def banned_account(user_id):
    user = db.session.get(User, user_id)
    if not user or not user.is_banned:
        return redirect(url_for('login'))
    return render_template('page_account_banned.html', user=user)

@app.route('/account-banned/<int:user_id>/appeal', methods=['POST'])
def submit_ban_appeal(user_id):
    user = db.session.get(User, user_id)
    if not user or not user.is_banned:
        return redirect(url_for('login'))
    appeal = request.form.get('appeal', '').strip()
    if len(appeal) < 10:
        flash('اكتب تفاصيل الاعتراض بشكل أوضح (10 أحرف على الأقل).', 'error')
    else:
        user.ban_appeal = appeal[:3000]
        user.appeal_status = 'قيد المراجعة'
        db.session.commit()
        flash('تم إرسال اعتراضك للإدارة بنجاح.', 'success')
    return redirect(url_for('banned_account', user_id=user.id))

@app.route('/admin/account_action', methods=['POST'])
@admin_required
def admin_account_action():
    user_id = request.form.get('user_id', type=int)
    user = db.session.get(User, user_id) if user_id else None
    if not user:
        flash('لم يتم العثور على حساب بهذا المعرف.', 'error')
        return redirect(url_for('admin'))
    action = request.form.get('action', '')
    if action == 'reset_password':
        new_password = request.form.get('new_password', '')
        if len(new_password) < 8:
            flash('كلمة المرور الجديدة يجب أن تكون 8 أحرف على الأقل.', 'error')
        else:
            user.set_password(new_password)
            db.session.commit()
            flash(f'تم تغيير كلمة مرور الحساب #{user.id}. أرسل كلمة المرور الجديدة لصاحب الحساب بشكل آمن.', 'success')
    elif action == 'ban':
        if user.role == 'admin':
            flash('لا يمكن حظر حساب مدير.', 'error')
        else:
            user.is_banned = True
            user.ban_reason = request.form.get('ban_reason', '').strip()[:500] or 'مخالفة شروط الاستخدام'
            user.ban_appeal = ''
            user.appeal_status = ''
            db.session.commit()
            flash(f'تم حظر الحساب #{user.id}.', 'success')
    elif action == 'unban':
        user.is_banned = False
        user.ban_reason = ''
        user.ban_appeal = ''
        user.appeal_status = ''
        db.session.commit()
        flash(f'تم رفع الحظر عن الحساب #{user.id}.', 'success')
    elif action == 'appeal_reviewed':
        user.appeal_status = 'تمت المراجعة'
        db.session.commit()
        flash('تم تحديث حالة الاعتراض.', 'success')
    elif action == 'make_trusted_merchant':
        if user.role == 'admin':
            flash('لا يمكن تغيير نوع حساب المدير.', 'error')
        else:
            user.role = 'merchant'
            user.is_trusted_merchant = True
            user.merchant_tier = 'merchant'
            db.session.commit()
            flash(f'تم تحويل الحساب #{user.id} إلى تاجر عادي.', 'success')
    elif action == 'make_wholesale_merchant':
        if user.role == 'admin':
            flash('لا يمكن تغيير نوع حساب المدير.', 'error')
        else:
            user.role = 'merchant'
            user.is_trusted_merchant = True
            user.merchant_tier = 'wholesale'
            db.session.commit()
            flash(f'تم تحويل الحساب #{user.id} إلى تاجر جملة.', 'success')
    elif action == 'set_standard_merchant':
        if user.role == 'admin':
            flash('لا يمكن تغيير نوع حساب المدير.', 'error')
        else:
            user.role = 'merchant'
            user.is_trusted_merchant = True
            user.merchant_tier = 'merchant'
            db.session.commit()
            flash(f'تم تحديد الحساب #{user.id} كتاجر عادي.', 'success')
    elif action == 'remove_merchant':
        if user.role == 'admin':
            flash('لا يمكن تغيير نوع حساب المدير.', 'error')
        elif user.is_trusted_merchant or user.role == 'merchant':
            user.role = 'user'
            user.is_trusted_merchant = False
            user.merchant_tier = 'merchant'
            db.session.commit()
            flash(f'تم إرجاع الحساب #{user.id} إلى حساب عام وإلغاء السعر الخاص بالتاجر.', 'success')
        else:
            flash('هذا الحساب عام بالفعل.', 'info')
    elif action == 'remove_employee':
        if user.role != 'employee':
            flash('هذا الحساب ليس موظفاً حالياً.', 'info')
        else:
            user.role = 'user'
            db.session.commit()
            flash(f'تم إلغاء صلاحيات الموظف للحساب #{user.id} وإعادته إلى حساب عادي.', 'success')
    return redirect(url_for('admin_accounts', account_id=user.id))

@app.route('/admin/handle_deposit/<int:deposit_id>', methods=['POST'])
@admin_required
def handle_deposit(deposit_id):
    deposit = DepositRequest.query.get_or_404(deposit_id)
    action = request.form.get('action', '').strip()
    if deposit.status != 'قيد المراجعة':
        flash('تمت معالجة طلب التحويل هذا سابقاً.', 'error')
        return redirect(url_for('admin_deposits_page'))
    if action == 'approve':
        user = db.session.get(User, deposit.user_id)
        if not user:
            flash('تعذر العثور على حساب صاحب الطلب.', 'error')
            return redirect(url_for('admin_deposits_page'))
        user.balance_usd = (user.balance_usd or 0) + (deposit.amount or 0)
        deposit.status = 'مقبول'
        deposit.rejection_reason = ''
        send_user_notification(user.id, 'تم شحن محفظتك', f'تمت الموافقة على طلب الشحن وإضافة ${format_money(deposit.amount)} إلى حسابك.', url_for('deposit'))
        db.session.commit()
        flash(f'تم قبول طلب الشحن #{deposit.id} وإضافة ${format_money(deposit.amount)} إلى المحفظة.', 'success')
    elif action == 'reject':
        reason = request.form.get('reject_reason', '').strip()
        if not reason:
            flash('اكتب سبب رفض التحويل ليظهر للمستخدم.', 'error')
            return redirect(url_for('admin_deposits_page'))
        deposit.status = 'مرفوض'
        deposit.rejection_reason = reason[:500]
        send_user_notification(deposit.user_id, 'تم رفض طلب الشحن', f'سبب الرفض: {deposit.rejection_reason}', url_for('deposit'))
        db.session.commit()
        flash(f'تم رفض طلب الشحن #{deposit.id} مع حفظ سبب الرفض.', 'success')
    else:
        flash('الإجراء غير معروف.', 'error')
    return redirect(url_for('admin_deposits_page'))

@app.route('/admin/order/<int:order_id>/status', methods=['POST'])
@admin_required
def update_order_status(order_id):
    order = Order.query.get_or_404(order_id)
    action = (request.form.get('action') or '').strip().lower()
    reason = (request.form.get('reason') or '').strip()
    delivery_details = (request.form.get('delivery_details') or '').strip()[:10000]
    if delivery_details:
        order.delivery_details = delivery_details
    previous = order.status
    if action == 'complete':
        order.status = 'مكتمل'
        order.admin_status_override = True
        order.status_note = reason[:1000] or 'تم تحديد الطلب كمكتمل من لوحة الإدارة.'
        award_completed_order_points(order)
        message = 'تم تحديد الطلب كمكتمل.'
    elif action == 'reject':
        if not reason:
            flash('اكتب سبب رفض الطلب ليظهر للمستخدم.', 'error')
            return redirect(url_for('admin_orders_page'))
        order.status = 'مرفوض'
        order.admin_status_override = True
        refund_order_once(order, 'سبب الرفض: ' + reason)
        order.status_note = 'سبب الرفض: ' + reason[:900] + (' — تم استرداد المبلغ.' if order.refunded else '')
        message = 'تم رفض الطلب وإرجاع المبلغ إذا لم يكن مسترداً سابقاً.'
    elif action == 'refund':
        was_refunded = order.refunded
        order.status = 'تم استرداد المبلغ'
        order.admin_status_override = True
        order.status_note = reason[:1000] or 'تم استرداد المبلغ من لوحة الإدارة.'
        refund_order_once(order, order.status_note)
        message = 'تم استرداد المبلغ وإضافته إلى رصيد المستخدم.' if not was_refunded else 'المبلغ مسترد سابقاً؛ لم تتم إضافته مرة ثانية.'
    else:
        flash('الإجراء المحدد غير صالح.', 'error')
        return redirect(url_for('admin_orders_page'))
    send_user_notification(order.user_id, f'تحديث حالة الطلب #{order.id}',
        f'تم تحديث حالة طلب {order.service_name} من «{previous}» إلى «{order.status}». ' + (('التفاصيل: ' + reason[:300]) if reason else ''),
        url_for('my_orders'))
    db.session.commit()
    flash(message, 'success')
    return redirect(url_for('admin_orders_page'))


@app.route('/admin/complete_order/<int:order_id>', methods=['POST'])
@admin_required
def complete_order(order_id):
    # Backward-compatible route for older admin pages/bookmarks.
    order = Order.query.get_or_404(order_id)
    order.status = 'مكتمل'
    order.admin_status_override = True
    order.status_note = 'تم تحديد الطلب كمكتمل من لوحة الإدارة.'
    award_completed_order_points(order)
    send_user_notification(order.user_id, f'تحديث حالة الطلب #{order.id}', f'تم تحديد طلب {order.service_name} كمكتمل.', url_for('my_orders'))
    db.session.commit()
    flash('تم تحديث حالة الطلب.', 'success')
    return redirect(url_for('admin_orders_page'))

@app.route('/admin/handle_verification/<int:req_id>', methods=['POST'])
@admin_required
def handle_verification(req_id):
    req = VerificationRequest.query.get_or_404(req_id); action=request.form.get('action')
    if action == 'approve':
        req.user.is_verified=True; req.status='approved'; req.rejection_reason=''
    else:
        reason=request.form.get('reject_reason','').strip()
        if not reason:
            flash('اكتب سبب الرفض ليظهر للمستخدم.', 'error'); return redirect(url_for('admin'))
        req.status='rejected'; req.rejection_reason=reason
    db.session.commit(); flash('تم تحديث طلب التوثيق.', 'success'); return redirect(url_for('admin'))

@app.route('/admin/withdraw_balance', methods=['POST'])
@admin_required
def withdraw_balance():
    user_id = request.form.get('user_id', type=int)
    amount = request.form.get('amount', type=float)
    reason = request.form.get('reason', '').strip()
    user = User.query.filter_by(id=user_id).with_for_update().first() if user_id else None
    if not user:
        flash('لم يتم العثور على حساب بهذا المعرف.', 'error')
    elif amount is None or not math.isfinite(amount) or amount <= 0 or round(amount, 2) != amount:
        flash('أدخل مبلغاً صحيحاً أكبر من صفر وبحد أقصى منزلتين عشريتين.', 'error')
    elif not reason:
        flash('اكتب سبب سحب الرصيد ليصل إلى إشعارات الزبون.', 'error')
    elif amount > (user.balance_usd or 0):
        flash(f'الرصيد غير كافٍ. الرصيد الحالي ${format_money(user.balance_usd)}.', 'error')
    else:
        # Keep a durable audit record and the balance change in one transaction.
        user.balance_usd = round((user.balance_usd or 0) - amount, 2)
        db.session.add(WalletTransaction(user_id=user.id, admin_id=current_user().id,
                                         transaction_type='withdrawal', amount=amount, reason=reason[:500]))
        send_user_notification(user.id, 'تم سحب مبلغ من محفظتك',
            f'تم سحب ${format_money(amount)} من رصيدك. السبب: {reason[:350]}', url_for('profile'))
        db.session.commit()
        flash(f'تم سحب ${format_money(amount)} من حساب #{user.id} وإرسال إشعار له.', 'success')
    return redirect(url_for('admin_wallet_page'))


@app.route('/admin/send_balance', methods=['POST'])
@admin_required
def send_balance():
    user=User.query.get(request.form.get('user_id',type=int)); amount=request.form.get('amount',type=float)
    if not user or amount is None or amount <= 0: flash('تحقق من ID والمبلغ.', 'error')
    else: user.balance_usd += amount; db.session.commit(); flash('تم إرسال الرصيد.', 'success')
    return redirect(url_for('admin_wallet_page'))

@app.route('/admin/add_employee', methods=['POST'])
@admin_required
def add_employee():
    username = request.form.get('username', '').strip()
    password = request.form.get('password', '')
    full_name = request.form.get('full_name', '').strip()[:120]
    if not username or len(username) > 80 or len(password) < 8:
        flash('أدخل اسم مستخدم صحيحاً وكلمة مرور من 8 أحرف على الأقل.', 'error')
    elif User.query.filter_by(username=username).first():
        flash('اسم المستخدم مستخدم مسبقاً.', 'error')
    else:
        staff = User(username=username, full_name=full_name or 'موظف YNOVA STORE', role='employee', balance_usd=0)
        staff.set_password(password)
        db.session.add(staff)
        db.session.commit()
        flash('تم إنشاء حساب الموظف. صلاحياته محصورة بالدعم والطلبات وطلبات التاجر والتوثيق.', 'success')
    return redirect(url_for('admin'))

@app.route('/admin/add_merchant', methods=['POST'])
@admin_required
def add_merchant():
    username=request.form.get('username','').strip(); password=request.form.get('password','')
    if not username or len(password)<8 or User.query.filter_by(username=username).first(): flash('تعذر إنشاء التاجر: تحقق من البيانات وكلمة المرور (8 أحرف على الأقل).', 'error')
    else:
        user=User(username=username, role='merchant', is_trusted_merchant=True, balance_usd=max(0, request.form.get('bonus',type=float) or 0)); user.set_password(password); db.session.add(user); db.session.commit(); flash('تم إنشاء حساب التاجر.', 'success')
    return redirect(url_for('admin'))

@app.route('/admin/add_payment', methods=['POST'])
@admin_required
def add_payment():
    name = request.form.get('name','').strip()
    if not name:
        flash('اكتب اسم طريقة الدفع.', 'error')
    else:
        db.session.add(PaymentMethod(name=name, qr_code_url=request.form.get('qr_code_url','').strip(), account_number=request.form.get('account_number','').strip(), instructions=request.form.get('instructions','').strip()))
        db.session.commit(); flash('تمت إضافة طريقة الدفع.', 'success')
    return redirect(url_for('admin'))

@app.route('/admin/delete_payment/<int:payment_id>', methods=['POST'])
@admin_required
def delete_payment(payment_id):
    payment = PaymentMethod.query.get_or_404(payment_id)
    db.session.delete(payment)
    db.session.commit()
    flash('تم حذف طريقة الدفع.', 'success')
    return redirect(url_for('admin'))

@app.route('/admin/add_sms_number_provider', methods=['POST'])
@admin_required
def add_sms_number_provider():
    name = request.form.get('name', '').strip()
    api_url = request.form.get('api_url', '').strip()
    api_key = request.form.get('api_key', '').strip()
    protocol = request.form.get('protocol', 'generic').strip()
    if not name or not api_url.startswith(('https://', 'http://')) or not api_key:
        flash('أدخل اسم مزوّد الأرقام ورابط API ومفتاح API بشكل صحيح.', 'error')
    else:
        db.session.add(SMSNumberProvider(name=name, api_url=api_url, api_key=api_key, protocol=protocol, notes=request.form.get('notes', '').strip()))
        db.session.commit()
        flash('تم حفظ إعدادات مزوّد الأرقام. تفعيل الشراء واستلام SMS يتطلب ضبط توافق API الخاص بالمزوّد.', 'success')
    return redirect(url_for('admin'))

@app.route('/admin/delete_sms_number_provider/<int:provider_id>', methods=['POST'])
@admin_required
def delete_sms_number_provider(provider_id):
    provider = SMSNumberProvider.query.get_or_404(provider_id)
    db.session.delete(provider)
    db.session.commit()
    flash('تم حذف إعدادات مزوّد الأرقام.', 'success')
    return redirect(url_for('admin'))

@app.route('/admin/add_agent', methods=['POST'])
@admin_required
def add_agent():
    db.session.add(Agent(name=request.form.get('name','').strip(), city=request.form.get('city','').strip(), phone=request.form.get('phone','').strip(), details=request.form.get('address','').strip())); db.session.commit(); flash('تمت إضافة الوكيل.', 'success'); return redirect(url_for('admin'))

@app.route('/admin/delete_agent/<int:agent_id>', methods=['POST'])
@admin_required
def delete_agent(agent_id):
    agent = db.session.get(Agent, agent_id)
    if not agent:
        flash('الوكيل غير موجود أو تم حذفه مسبقاً.', 'error')
    else:
        db.session.delete(agent)
        db.session.commit()
        flash('تم حذف الوكيل بنجاح.', 'success')
    return redirect(url_for('admin'))

def syria_market_request(provider, method, path, payload=None, timeout=25):
    """Call Syria Market REST API from the server; token never reaches the browser."""
    base = (provider.api_url or 'https://api.syrimarket.com/client/api/v1').rstrip('/')
    token = reveal_api_key(provider.api_key)
    response = requests.request(method.upper(), base + '/' + path.lstrip('/'),
        headers={'Authorization': f'Bearer {token}', 'Accept': 'application/json',
                 'Content-Type': 'application/json', **({'Idempotency-Key': str(uuid.uuid4())} if method.upper() == 'POST' else {})},
        json=payload if method.upper() != 'GET' else None, timeout=timeout)
    response.raise_for_status()
    data = response.json()
    if isinstance(data, dict) and (data.get('success') is False or data.get('error')):
        raise ValueError(str(data.get('message') or data.get('error')))
    return data


def gh_store_request(provider, method, path, payload=None, params=None, timeout=25, reference=None):
    """GH Store v1 JSON client. API keys remain server-side and are never exposed to templates."""
    base = (provider.api_url or 'https://api.gh-store.me/v1').rstrip('/')
    if not base.endswith('/v1'):
        base += '/v1'
    key = reveal_api_key(provider.live_api_key or provider.api_key)
    headers = {'Authorization': f'Bearer {key}', 'Accept': 'application/json'}
    if payload is not None:
        headers['Content-Type'] = 'application/json'
    if reference:
        payload = dict(payload or {})
        payload['reference'] = str(reference)
    response = requests.request(method.upper(), f"{base}/{path.lstrip('/')}", headers=headers,
                                json=payload if payload is not None else None,
                                params=params, timeout=timeout)
    if response.status_code == 304:
        return {'_not_modified': True}
    try:
        data = response.json()
    except ValueError:
        data = {'error': {'code': 'invalid_json'}}
    if response.status_code >= 400:
        error = data.get('error', {}) if isinstance(data, dict) else {}
        code = error.get('code', 'http_error') if isinstance(error, dict) else str(error)
        raise ValueError(f'GH Store {response.status_code}: {code}')
    return data if isinstance(data, dict) else {'data': data}


def gh_unwrap(data, *keys):
    """Unwrap GH Store response envelopes without assuming one wrapper layout."""
    wanted = tuple(keys) or ('data', 'products', 'items', 'results', 'catalog')
    current = data
    # APIs may return {products:[...]}, {data:{products:[...]}},
    # {data:{items:[...]}}, or an additional {result:...} envelope.
    for _ in range(6):
        if isinstance(current, list):
            return current
        if not isinstance(current, dict):
            return current
        found = False
        for key in wanted + ('data', 'result', 'catalog', 'items', 'results'):
            value = current.get(key)
            if isinstance(value, (list, dict)):
                current = value
                found = True
                break
        if not found:
            return current
    return current


def gh_extract_products(data):
    """Find product arrays in the documented GH Store JSON envelope variants."""
    value = gh_unwrap(data, 'products', 'items', 'results', 'catalog', 'data')
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        for key in ('products', 'items', 'results', 'catalog'):
            candidate = value.get(key)
            if isinstance(candidate, list):
                return candidate
    return None


def _samacard_normalize_field(value):
    value = str(value or '').strip().lower()
    value = re.sub(r'[\s_\-]+', '', value)
    return value


def samacard_product_metadata(provider, product_id):
    row = SMMCatalogService.query.filter_by(provider_id=provider.id, service_code=str(product_id)).first()
    if not row or not row.package_json:
        return {}
    try:
        value = json.loads(row.package_json)
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def samacard_order_parameters(provider, service, link, quantity, order_uuid):
    """Build only the input parameters documented for the selected SamaCard product."""
    metadata = samacard_product_metadata(provider, service.api_service_id)
    expected = metadata.get('params') or metadata.get('parameters') or []
    if isinstance(expected, dict):
        expected = list(expected.keys())
    if not isinstance(expected, list):
        expected = []

    submitted = {}
    for line in str(link or '').splitlines():
        if ':' in line:
            label, value = line.split(':', 1)
            if label.strip() and value.strip():
                submitted[_samacard_normalize_field(label)] = value.strip()
    raw_link = str(link or '').strip()
    if raw_link and not submitted:
        submitted[_samacard_normalize_field(service.input_label or 'playerId')] = raw_link

    aliases = {
        'playerid': 'playerId', 'playeridentifier': 'playerId', 'gameid': 'playerId',
        'accountid': 'playerId', 'uid': 'playerId', 'معرفاللاعب': 'playerId',
        'ايدياللاعب': 'playerId', 'رقماللاعب': 'playerId', 'idاللاعب': 'playerId',
        'serverid': 'serverId', 'معرفالسيرفر': 'serverId', 'رقمالسيرفر': 'serverId',
        'zoneid': 'zoneId', 'region': 'region', 'code': 'code', 'كود': 'code',
        'email': 'email', 'البريدالالكتروني': 'email', 'username': 'username',
        'اسمالمستخدم': 'username', 'password': 'password', 'كلمةالمرور': 'password',
    }
    params = {'qty': int(quantity), 'order_uuid': str(order_uuid)}
    used = set()

    def resolve_key(label, explicit=None):
        explicit = str(explicit or '').strip()
        candidate = explicit or str(label or '').strip()
        norm = _samacard_normalize_field(candidate)
        if norm in aliases:
            return aliases[norm]
        # SamaCard's documented camel-case Player ID parameter.
        if norm in ('playerid', 'player_id'):
            return 'playerId'
        return re.sub(r'[^A-Za-z0-9_]', '', candidate) or 'playerId'

    if expected:
        for field in expected:
            if isinstance(field, dict):
                label = field.get('label') or field.get('name') or field.get('key') or ''
                if isinstance(label, dict):
                    label = label.get('ar') or label.get('en') or field.get('key') or ''
                explicit_key = field.get('key') or field.get('param') or ''
            else:
                label, explicit_key = str(field), ''
            key = resolve_key(label, explicit_key)
            value = submitted.get(_samacard_normalize_field(label))
            if value is None and explicit_key:
                value = submitted.get(_samacard_normalize_field(explicit_key))
            if value is None:
                value = submitted.get(_samacard_normalize_field(key))
            if value is None and raw_link and not submitted and not params.get('_raw_link_used'):
                value = raw_link
                params['_raw_link_used'] = True
            if value is None:
                raise ValueError('بيانات المنتج غير مكتملة لدى SamaCard. الحقل المطلوب: ' + str(label))
            params[key] = value
            used.add(_samacard_normalize_field(label))
    else:
        # Fallback for older catalog entries: the documented generic playerId field.
        for normalized, value in submitted.items():
            original = next((line.split(':', 1)[0].strip() for line in str(link or '').splitlines() if ':' in line and _samacard_normalize_field(line.split(':', 1)[0]) == normalized), '')
            key = resolve_key(original or service.input_label or 'playerId')
            params[key] = value
        if raw_link and not submitted:
            params['playerId'] = raw_link
    params.pop('_raw_link_used', None)
    return params


def samacard_allowed_quantities(metadata):
    values = metadata.get('qty_values') if isinstance(metadata, dict) else None
    if isinstance(values, list):
        clean = []
        for value in values:
            try:
                number = int(value)
                if number > 0:
                    clean.append(number)
            except (TypeError, ValueError):
                continue
        return sorted(set(clean))
    return None


def samacard_request(provider, method, path, payload=None, params=None, timeout=25):
    """Call SamaCard client API; token is kept server-side and sent in api-token header."""
    base = (provider.api_url or 'https://api.samacard.com').strip().rstrip('/')
    # SamaCard's documented base URL is the API host; avoid duplicating /client/api
    # when an operator accidentally stores the full client/api endpoint.
    if base.endswith('/client/api'):
        base = base[:-len('/client/api')].rstrip('/')
    token = reveal_api_key(provider.api_key)
    response = requests.request(method.upper(), base + '/' + path.lstrip('/'),
        headers={'api-token': token, 'Accept': 'application/json',
                 'Content-Type': 'application/json'},
        json=payload if method.upper() in ('POST', 'PUT', 'PATCH') else None,
        params=params, timeout=timeout)
    # SamaCard may return a JSON business error with HTTP 500. Parse that body
    # BEFORE raise_for_status so code 107 is not mistaken for an ambiguous timeout.
    try:
        data = response.json()
    except ValueError:
        if not response.ok:
            raise ValueError(f'SamaCard HTTP {response.status_code}: {(response.text or "")[:700]}')
        raise ValueError('استجابة SamaCard ليست JSON صالحاً.')
    if isinstance(data, dict):
        status = str(data.get('status', '')).lower()
        try:
            code = int(data.get('code'))
        except (TypeError, ValueError):
            code = None
        if data.get('success') is False or data.get('error') or status in ('error', 'failed') or code in (100, 105, 106, 107, 108, 109, 110, 111, 112, 120, 121, 122, 123, 130):
            labels = {100:'الرصيد غير كافٍ',105:'الكمية غير متوفرة',106:'الكمية غير مسموحة',107:'معرّف اللاعب محظور لدى سما كارد؛ تحقق من Player ID أو من تفعيل الخدمة لهذا المعرّف',108:'مطلوب تحقق بخطوتين',109:'المنتج محذوف أو غير موجود',110:'المنتج غير متاح الآن',111:'أعد المحاولة لاحقاً',112:'الكمية صغيرة جداً',120:'مفتاح API مطلوب',121:'مفتاح API خاطئ',122:'استخدام API غير مسموح',123:'عنوان IP غير مسموح',130:'الموقع تحت الصيانة'}
            provider_msg = str(data.get('msg') or data.get('message') or data.get('error') or '').strip()
            detail_code = str(data.get('error_code') or '').strip()
            if code == 107 and detail_code == 'once_per_account':
                provider_msg = provider_msg or 'هذا المنتج مسموح مرة واحدة لكل حساب لعبة أو أن مستوى الحساب لا يسمح به.'
            elif code == 107 and detail_code in ('code_invalid', 'code_used'):
                provider_msg = provider_msg or ('كود الدفع غير صالح.' if detail_code == 'code_invalid' else 'كود الدفع مستخدم مسبقاً.')
            if code is not None:
                suffix = f' ({detail_code})' if detail_code else ''
                raise ValueError(f"SamaCard code={code}{suffix}: {labels.get(code, provider_msg or 'رفض المزود الطلب')} — {provider_msg}"[:900])
            raise ValueError(f"SamaCard رفض الطلب: {provider_msg or status or 'خطأ غير معروف'}"[:900])
    if not response.ok:
        raise ValueError(f'SamaCard HTTP {response.status_code}: {json.dumps(data, ensure_ascii=False)[:700]}')
    return data


def samacard_find_order_by_uuid(provider, order_uuid):
    """Look up a previously submitted SamaCard order by its idempotency UUID.

    SamaCard's documentation specifies check?uuid=1 for UUID lookup; `orders`
    contains the original order_uuid value, not the provider's numeric order_id.
    """
    checked = samacard_request(provider, 'GET', 'client/api/check',
        params={'orders': json.dumps([str(order_uuid)]), 'uuid': 1}, timeout=12)
    rows = checked.get('data', checked) if isinstance(checked, dict) else checked
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict):
                return row
        return None
    if isinstance(rows, dict):
        # Some responses wrap the list under a secondary key.
        for key in ('orders', 'items', 'results'):
            value = rows.get(key)
            if isinstance(value, list):
                return next((x for x in value if isinstance(x, dict)), None)
        if any(k in rows for k in ('order_id', 'id', 'order', 'status')):
            return rows
    return None


def alwan_store_request(provider, method, path, payload=None, params=None, timeout=25):
    """Call 3lwan Store API. The API token is sent only from the server."""
    base = (provider.api_url or 'https://3lwan-store.com').rstrip('/')
    token = reveal_api_key(provider.api_key)
    response = requests.request(method.upper(), base + '/' + path.lstrip('/'),
        headers={'api-token': token, 'Accept': 'application/json',
                 'Content-Type': 'application/json'},
        json=payload if method.upper() in ('POST', 'PUT', 'PATCH') else None,
        params=params, timeout=timeout)
    response.raise_for_status()
    try:
        data = response.json()
    except ValueError:
        raise ValueError('استجابة علوان ستور ليست JSON صالحاً.')
    if isinstance(data, dict):
        status = str(data.get('status', '')).lower()
        if data.get('success') is False or data.get('error') or status in ('error', 'failed'):
            raise ValueError(str(data.get('message') or data.get('error') or data.get('code') or 'رفض API الطلب'))
        try:
            api_code = int(data.get('code'))
        except (TypeError, ValueError):
            api_code = None
        if api_code in (120, 121, 122, 123, 130):
            error_labels = {120: 'توكن API مطلوب', 121: 'توكن API غير صالح', 122: 'غير مسموح باستخدام API', 123: 'عنوان IP غير مسموح', 130: 'الموقع في وضع الصيانة'}
            raise ValueError(f"{error_labels.get(api_code, 'خطأ API')} ({api_code})")
    return data


def serva_api_request(provider, payload, timeout=30):
    """Call Serva digital-products API; credentials stay server-side."""
    base = (provider.api_url or 'https://serva-s.com/api/v1').rstrip('/')
    token = reveal_api_key(provider.api_key)
    response = requests.post(base, json={**payload, 'key': token},
        headers={'Accept': 'application/json', 'Content-Type': 'application/json'}, timeout=timeout)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) and not isinstance(data, list):
        raise ValueError('استجابة Serva غير مفهومة.')
    if isinstance(data, dict) and data.get('error'):
        raise ValueError(str(data.get('error')))
    return data


def unwrap_api_list(data, *keys):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in keys:
            value = data.get(key)
            if isinstance(value, list):
                return value
            if isinstance(value, dict):
                nested = unwrap_api_list(value, *keys)
                if nested:
                    return nested
        for key in ('data', 'result', 'catalog'):
            value = data.get(key)
            if isinstance(value, dict):
                found = unwrap_api_list(value, *keys)
                if found:
                    return found
    return []


@app.route('/admin/add_smm_provider', methods=['POST'])
@admin_required
def add_smm_provider():
    name = request.form.get('provider_name', '').strip()
    protocol = request.form.get('api_protocol', 'legacy').strip()
    api_url = request.form.get('api_url', '').strip()
    if protocol == 'syria_market' and not api_url:
        api_url = 'https://api.syrimarket.com/client/api/v1'
    if protocol == 'alwan_store' and not api_url:
        api_url = 'https://3lwan-store.com'
    if protocol == 'samacard' and not api_url:
        api_url = 'https://api.samacard.com'
    if protocol == 'serva' and not api_url:
        api_url = 'https://serva-s.com/api/v1'
    if protocol == 'gh_store' and not api_url:
        api_url = 'https://api.gh-store.me/v1'
    test_key = request.form.get('test_api_key', '').strip()
    live_key = request.form.get('live_api_key', '').strip() or request.form.get('api_key', '').strip()
    if not name or not api_url.startswith(('https://', 'http://')) or not live_key:
        flash('أدخل اسم المزوّد ورابط API والمفتاح الفعلي.', 'error')
    else:
        db.session.add(SMMProvider(name=name, api_url=api_url, api_key=protect_api_key(live_key),
            test_api_key=protect_api_key(test_key), live_api_key=protect_api_key(live_key), api_protocol=protocol))
        db.session.commit()
        flash('تم حفظ إعدادات مزوّد API. المفتاح محفوظ بشكل مشفّر.', 'success')
    return redirect(url_for('admin'))

@app.route('/admin/test_smm_provider/<int:provider_id>', methods=['POST'])
@admin_required
def test_smm_provider(provider_id):
    provider = SMMProvider.query.get_or_404(provider_id)
    try:
        if provider.api_protocol == 'gh_store':
            profile = gh_store_request(provider, 'GET', 'balance')
            balance = int(profile.get('balanceCents', 0)) / 100
            currency = profile.get('currency', 'USD')
        elif provider.api_protocol == 'syria_market':
            data = syria_market_request(provider, 'GET', 'profile')
            profile = data.get('data', data) if isinstance(data, dict) else {}
            balance = profile.get('balance', profile.get('wallet_balance', 'متصل')) if isinstance(profile, dict) else 'متصل'
            currency = profile.get('currency', 'USD') if isinstance(profile, dict) else ''
        elif provider.api_protocol == 'serva':
            profile = serva_api_request(provider, {'action': 'balance'})
            balance = profile.get('balance', 'غير متاح') if isinstance(profile, dict) else 'غير متاح'
            currency = profile.get('currency', 'USD') if isinstance(profile, dict) else 'USD'
        elif provider.api_protocol == 'samacard':
            profile = samacard_request(provider, 'GET', 'client/api/profile')
            while isinstance(profile, dict) and isinstance(profile.get('data'), dict):
                profile = profile['data']
            balance = profile.get('balance', profile.get('wallet_balance', 'غير متاح')) if isinstance(profile, dict) else 'غير متاح'
            currency = profile.get('currency', 'USD') if isinstance(profile, dict) else 'USD'
        elif provider.api_protocol == 'alwan_store':
            profile = alwan_store_request(provider, 'GET', 'client/api/profile/')
            while isinstance(profile, dict) and isinstance(profile.get('data'), dict):
                profile = profile['data']
            balance = profile.get('balance', profile.get('wallet_balance', 'غير متاح')) if isinstance(profile, dict) else 'غير متاح'
            currency = profile.get('currency', 'USD') if isinstance(profile, dict) else 'USD'
        else:
            response = requests.post(provider.api_url, data={'key': reveal_api_key(provider.test_api_key or provider.api_key), 'action': 'balance'}, timeout=15)
            response.raise_for_status(); data = response.json()
            if data.get('error'): raise ValueError(str(data['error']))
            balance, currency = data.get('balance', 'غير متاح'), data.get('currency', '')
        flash(f'نجح اختبار API للمزوّد {provider.name}. الرصيد: {balance} {currency}', 'success')
    except Exception as exc:
        flash(f'فشل اختبار API للمزوّد {provider.name}: {str(exc)[:220]}', 'error')
    return redirect(url_for('admin'))

@app.route('/admin/fetch_smm_services/<int:provider_id>', methods=['POST'])
@admin_required
def fetch_smm_services(provider_id):
    provider = SMMProvider.query.get_or_404(provider_id)
    try:
        if provider.api_protocol == 'gh_store':
            data = gh_store_request(provider, 'GET', 'products')
            products = gh_extract_products(data)
            if products is None:
                shape = ', '.join(list(data.keys())[:12]) if isinstance(data, dict) else type(data).__name__
                raise ValueError(f'استجابة كتالوج GH Store لا تحتوي قائمة منتجات معروفة (مفاتيح الاستجابة: {shape}).')
            # Preserve package hierarchy and fields. Do not wipe old imported rows if refresh fails.
            imported_count = 0
            for product in products:
                if not isinstance(product, dict):
                    continue
                product_name = product.get('name', {})
                if isinstance(product_name, dict):
                    product_name = product_name.get('ar') or product_name.get('en') or 'GH Store'
                packages = product.get('packages') or []
                for package in packages:
                    if not isinstance(package, dict) or package.get('id') is None:
                        continue
                    package_name = package.get('name', {})
                    if isinstance(package_name, dict):
                        package_name = package_name.get('ar') or package_name.get('en') or str(package['id'])
                    cents = int(package.get('priceCents') or 0)
                    existing = SMMCatalogService.query.filter_by(provider_id=provider.id, service_code=str(package['id'])).first()
                    row = existing or SMMCatalogService(provider_id=provider.id, service_code=str(package['id']))
                    row.name = str(package_name)[:240]
                    row.category_name = str(product_name)[:160]
                    row.rate = cents / 100.0
                    row.min_quantity = 1
                    row.max_quantity = max(1, int(package.get('maxQuantity') or 1))
                    row.package_json = json.dumps({'productId': product.get('id'), 'package': package}, ensure_ascii=False)
                    if not existing:
                        db.session.add(row)
                    imported_count += 1
            if not imported_count:
                raise ValueError('لم يعِد GH Store أي باقات صالحة.')
            db.session.commit()
            flash(f'تم استيراد {imported_count} باقة من GH Store مع حقولها.', 'success')
            return redirect(url_for('admin_gh_store', provider_id=provider.id))
        elif provider.api_protocol == 'samacard':
            data = samacard_request(provider, 'GET', 'client/api/products')
            items = unwrap_api_list(data, 'products', 'items', 'data')
        elif provider.api_protocol == 'alwan_store':
            data = alwan_store_request(provider, 'GET', 'client/api/products/')
            items = unwrap_api_list(data, 'products', 'items', 'data')
        elif provider.api_protocol == 'syria_market':
            # Syria Market documents the v1 products endpoint; tree is a fallback for catalog layouts.
            data = syria_market_request(provider, 'GET', 'catalog/products')
            items = unwrap_api_list(data, 'products', 'items', 'services')
            if not items:
                tree = syria_market_request(provider, 'GET', 'catalog/tree')
                def walk(nodes):
                    out=[]
                    for node in nodes if isinstance(nodes, list) else []:
                        if not isinstance(node, dict): continue
                        out.extend(node.get('products') or [])
                        out.extend(walk(node.get('categories') or node.get('children') or []))
                    return out
                roots = unwrap_api_list(tree, 'categories', 'tree', 'items')
                items = walk(roots)
        else:
            response = requests.post(provider.api_url, data={'key': reveal_api_key(provider.api_key), 'action': 'services'}, timeout=20)
            response.raise_for_status(); data = response.json()
            if isinstance(data, dict) and data.get('error'): raise ValueError(str(data['error']))
            items = data if isinstance(data, list) else []
        if not items:
            raise ValueError('لم يعِد API أي منتجات. تحقق من صلاحية المفتاح ومسار الكتالوج.')
        imported_count = 0
        SMMCatalogService.query.filter_by(provider_id=provider.id).delete(synchronize_session=False)
        for item in items:
            if not isinstance(item, dict): continue
            code = item.get('product_id', item.get('productId', item.get('id', item.get('service'))))
            if code is None: continue
            pricing = item.get('pricing') if isinstance(item.get('pricing'), dict) else {}
            rate = item.get('price', item.get('rate', pricing.get('price', pricing.get('base', 0)))) or 0
            try: rate = float(rate)
            except (TypeError, ValueError): rate = 0
            qty_values = item.get('qty_values')
            if isinstance(qty_values, dict):
                qmin = qty_values.get('min', qty_values.get('minimum', 1))
                qmax = qty_values.get('max', qty_values.get('maximum', 10000))
            elif isinstance(qty_values, list):
                allowed = []
                for qv in qty_values:
                    try:
                        qv = int(qv)
                        if qv > 0: allowed.append(qv)
                    except (TypeError, ValueError):
                        pass
                qmin, qmax = (min(allowed), max(allowed)) if allowed else (1, 10000)
            else:
                qmin, qmax = 1, (1 if str(item.get('product_type') or '').lower() == 'package' else 10000)
            minimum = item.get('min_quantity', item.get('min', qmin)) or qmin
            maximum = item.get('max_quantity', item.get('max', qmax)) or qmax
            try: minimum=max(1,int(minimum)); maximum=max(minimum,int(maximum))
            except (TypeError,ValueError): minimum,maximum=1,10000
            db.session.add(SMMCatalogService(provider_id=provider.id, service_code=str(code),
                name=str(item.get('name') or item.get('title') or code),
                category_name=str(item.get('category_name') or item.get('category') or item.get('categoryName') or ''),
                rate=rate, min_quantity=minimum, max_quantity=maximum,
                package_json=json.dumps(item, ensure_ascii=False, default=str)))
            imported_count += 1
        if not imported_count: raise ValueError('لم تتضمن الاستجابة معرّفات منتجات صالحة.')
        db.session.commit()
        flash(f'تم استيراد {imported_count} منتج من {provider.name}. اربط المنتجات المطلوبة من نموذج إضافة الخدمة.', 'success')
    except Exception as exc:
        db.session.rollback(); flash(f'تعذر جلب خدمات API: {str(exc)[:220]}', 'error')
    return redirect(url_for('admin'))

@app.route('/admin/gh-store/<int:provider_id>')
@admin_required
def admin_gh_store(provider_id):
    provider = SMMProvider.query.get_or_404(provider_id)
    if provider.api_protocol != 'gh_store':
        abort(404)
    page = max(1, request.args.get('page', 1, type=int) or 1)
    search_text = (request.args.get('q') or '').strip()[:120]
    per_page = 40
    base_query = SMMCatalogService.query.filter_by(provider_id=provider.id)
    if search_text:
        like = f'%{search_text}%'
        base_query = base_query.filter(db.or_(
            SMMCatalogService.name.ilike(like),
            SMMCatalogService.display_name_ar.ilike(like),
            SMMCatalogService.category_name.ilike(like),
            SMMCatalogService.service_code.ilike(like)
        ))
    base_query = base_query.order_by(SMMCatalogService.category_name, SMMCatalogService.name)
    total_packages = base_query.count()
    pages = max(1, (total_packages + per_page - 1) // per_page)
    page = min(page, pages)
    rows = base_query.offset((page - 1) * per_page).limit(per_page).all()
    categories = Category.query.order_by(Category.parent_id.isnot(None), Category.sort_order, Category.name).all()
    published_ids = {str(x.api_service_id) for x in Service.query.filter_by(api_provider_id=provider.id).all() if x.api_service_id}
    return render_template('page_admin_gh_store.html', provider=provider, packages=rows, categories=categories, published_ids=published_ids, page=page, pages=pages, total_packages=total_packages, search_text=search_text)


@app.route('/admin/gh-store/package/<int:catalog_id>/publish', methods=['GET'])
@admin_required
def publish_gh_package_form(catalog_id):
    row = SMMCatalogService.query.get_or_404(catalog_id)
    provider = SMMProvider.query.get_or_404(row.provider_id)
    if provider.api_protocol != 'gh_store' or not provider.is_active:
        abort(404)
    already_published = Service.query.filter_by(api_provider_id=provider.id, api_service_id=row.service_code).first()
    if already_published:
        flash('هذه الباقة منشورة مسبقاً. يمكنك تعديل المنتج من إدارة المنتجات.', 'info')
        return redirect(url_for('admin_gh_store', provider_id=provider.id))
    raw = json.loads(row.package_json or '{}')
    package = raw.get('package') if isinstance(raw, dict) else {}
    package = package if isinstance(package, dict) else {}
    categories = Category.query.order_by(Category.parent_id.isnot(None), Category.sort_order, Category.name).all()
    labels = []
    for item in package.get('fields') or []:
        if isinstance(item, dict) and item.get('key'):
            label = item.get('label') or {}
            labels.append({'key': item['key'], 'label': label.get('ar') or label.get('en') or item['key'], 'required': bool(item.get('required', True))})
    return render_template('page_admin_gh_publish_package.html', row=row, provider=provider, categories=categories, package=package, field_labels=labels)


@app.route('/admin/gh-store/package/<int:catalog_id>/publish', methods=['POST'])
@admin_required
def publish_gh_package(catalog_id):
    row = SMMCatalogService.query.get_or_404(catalog_id)
    provider = SMMProvider.query.get_or_404(row.provider_id)
    if provider.api_protocol != 'gh_store' or not provider.is_active:
        abort(404)
    category = Category.query.get(request.form.get('category_id', type=int))
    name = (request.form.get('name') or row.display_name_ar or row.name or '').strip()[:160]
    description = (request.form.get('description') or '').strip()
    try:
        public_price = float(request.form.get('price') or 0)
        merchant_price = max(0.0, float(request.form.get('merchant_price') or 0))
        wholesale_price = max(0.0, float(request.form.get('wholesale_price') or 0))
        image_url = save_uploaded_image('image_file') or (request.form.get('image_url') or '').strip()
        raw = json.loads(row.package_json or '{}')
    except (TypeError, ValueError) as exc:
        flash(f'تحقق من الأسعار والبيانات: {str(exc)[:120]}', 'error')
        return redirect(url_for('admin_gh_store', provider_id=provider.id))
    package = raw.get('package') if isinstance(raw, dict) else {}
    package = package if isinstance(package, dict) else {}
    if not category or not name or public_price <= 0:
        flash('اختر القسم واكتب اسم المنتج وحدد سعر البيع أكبر من صفر.', 'error')
        return redirect(url_for('admin_gh_store', provider_id=provider.id))
    fields = package.get('fields') or []
    field_labels = []
    for item in fields:
        if not isinstance(item, dict) or not item.get('key'):
            continue
        label = item.get('label') or {}
        field_labels.append(str(label.get('ar') or label.get('en') or item['key']))
    max_qty = max(1, int(package.get('maxQuantity') or 1))
    is_amount = package.get('amount') is not None
    # Prevent duplicate publication of the same provider package.
    service = Service.query.filter_by(api_provider_id=provider.id, api_service_id=row.service_code).first()
    if service is None:
        service = Service(api_provider_id=provider.id, api_service_id=row.service_code)
    service.name = name
    service.category_id = category.id
    # The store's SMM quantity calculator divides rate by 1000; scale the
    # per-unit GH selling prices so a quantity of 1 charges exactly this price.
    service.price = public_price * 1000.0
    service.price_per_1000 = public_price * 1000.0
    service.merchant_price = merchant_price * 1000.0
    service.wholesale_price = wholesale_price * 1000.0
    service.service_type = 'smm' if (is_amount or max_qty > 1) else 'smm_fixed'
    service.min_quantity = 1
    service.max_quantity = max_qty
    service.order_fields = json.dumps(field_labels, ensure_ascii=False)
    service.input_label = 'أدخل البيانات التالية كل حقل في سطر مستقل: ' + '، '.join(field_labels) if field_labels else ''
    service.requires_customer_input = bool(field_labels)
    service.image_url = image_url
    service.description = description
    service.start_time = ''  # Keep provider identity/internal automation details hidden from customers and merchants.
    service.is_available = True
    db.session.add(service)
    db.session.commit()
    flash('تمت إضافة باقة GH Store إلى منتجات المتجر وربطها تلقائياً. يمكنك تعديلها لاحقاً من إدارة المنتجات.', 'success')
    return redirect(url_for('admin_gh_store', provider_id=provider.id))


@app.route('/admin/gh-store/package/<int:catalog_id>/arabic-name', methods=['POST'])
@admin_required
def save_gh_package_arabic_name(catalog_id):
    row = SMMCatalogService.query.get_or_404(catalog_id)
    provider = SMMProvider.query.get_or_404(row.provider_id)
    if provider.api_protocol != 'gh_store':
        abort(404)
    arabic_name = request.form.get('display_name_ar', '').strip()[:240]
    if not arabic_name:
        flash('اكتب الاسم العربي قبل الحفظ.', 'error')
    else:
        row.display_name_ar = arabic_name
        db.session.commit()
        flash('تم حفظ الاسم العربي للباقة.', 'success')
    return redirect(url_for('admin_gh_store', provider_id=provider.id))


@app.route('/admin/quick-product', methods=['GET'])
@admin_required
def admin_quick_product():
    categories = Category.query.order_by(Category.parent_id.isnot(None), Category.sort_order, Category.name).all()
    return render_template('page_admin_quick_product.html', categories=categories)


@app.route('/admin/quick-product', methods=['POST'])
@admin_required
def create_quick_product():
    name = request.form.get('name', '').strip()
    category_id = request.form.get('category_id', type=int)
    try:
        price = float(request.form.get('price') or 0)
        image_url = save_uploaded_image('image_file') or request.form.get('image_url', '').strip()
    except (ValueError, TypeError) as exc:
        flash(str(exc) or 'تحقق من السعر والصورة.', 'error')
        return redirect(url_for('admin_quick_product'))
    description = request.form.get('description', '').strip()
    category = Category.query.get(category_id) if category_id else None
    if not name or not category or price <= 0:
        flash('أدخل اسم المنتج واختر القسم وحدد سعراً أكبر من صفر.', 'error')
        return redirect(url_for('admin_quick_product'))
    service = Service(
        name=name, category_id=category.id, price=price, price_per_1000=price,
        merchant_price=0, wholesale_price=0, min_quantity=1, max_quantity=1,
        input_label='', order_fields='[]', service_type='manual',
        requires_customer_input=False, image_url=image_url, description=description,
        start_time='تنفيذ يدوي', is_available=True
    )
    db.session.add(service)
    db.session.commit()
    flash('تم نشر المنتج بنجاح، وأصبح ظاهراً في المتجر بسعره وصورته ووصفه.', 'success')
    return redirect(url_for('admin_quick_product'))


@app.route('/admin/delete_smm_provider/<int:provider_id>', methods=['POST'])
@admin_required
def delete_smm_provider(provider_id):
    provider = SMMProvider.query.get_or_404(provider_id)
    for service in Service.query.filter_by(api_provider_id=provider.id).all():
        service.api_provider_id = None
    db.session.delete(provider); db.session.commit()
    flash('تم حذف مزوّد API وفصل الخدمات المرتبطة به.', 'success')
    return redirect(url_for('admin'))

@app.route('/admin/add_category', methods=['POST'])
@admin_required
def add_category():
    name = request.form.get('category_name', '').strip()
    if not name:
        flash('أدخل اسم القسم الرئيسي.', 'error')
    elif Category.query.filter_by(name=name, parent_id=None).first():
        flash('القسم الرئيسي موجود مسبقاً.', 'error')
    else:
        try:
            image_url = save_uploaded_image('category_image_file') or request.form.get('category_image_url', '').strip()
            last_order = db.session.query(db.func.max(Category.sort_order)).filter_by(parent_id=None).scalar()
            db.session.add(Category(name=name, parent_id=None, image_url=image_url, sort_order=(last_order or 0) + 1))
            db.session.commit()
            flash('تم إنشاء القسم الرئيسي مع صورته بنجاح.', 'success')
        except ValueError as exc:
            flash(str(exc), 'error')
    return redirect(url_for('admin'))

@app.route('/admin/update_category/<int:category_id>', methods=['POST'])
@admin_required
def update_category(category_id):
    category = Category.query.get_or_404(category_id)
    name = request.form.get('category_name', '').strip()
    if not name:
        flash('اسم القسم مطلوب.', 'error')
        return redirect(url_for('admin'))
    duplicate = Category.query.filter(Category.id != category.id, Category.name == name, Category.parent_id == category.parent_id).first()
    if duplicate:
        flash('يوجد قسم آخر بالاسم نفسه ضمن المستوى نفسه.', 'error')
        return redirect(url_for('admin'))
    try:
        uploaded = save_uploaded_image('category_image_file')
        image_url = uploaded or request.form.get('category_image_url', '').strip()
        category.name = name
        # Save descriptions only for subcategories; preserve main-category data.
        if category.parent_id:
            category.description = request.form.get('category_description', '').strip()[:2000]
        if image_url:
            category.image_url = image_url
        elif request.form.get('remove_category_image') == '1':
            category.image_url = ''
        category.sort_order = max(0, min(request.form.get('sort_order', type=int) or 0, 1000000))
        db.session.commit()
        flash('تم حفظ بيانات القسم ووصفه وصورته وترتيبه.', 'success')
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), 'error')
    return redirect(url_for('admin'))


@app.route('/admin/move_category/<int:category_id>/<direction>', methods=['POST'])
@admin_required
def move_category(category_id, direction):
    """Move a category up/down within its own parent group."""
    if direction not in ('up', 'down'):
        flash('اتجاه الترتيب غير صحيح.', 'error')
        return redirect(url_for('admin'))
    category = Category.query.get_or_404(category_id)
    siblings = Category.query.filter_by(parent_id=category.parent_id).order_by(Category.sort_order.asc(), Category.id.asc()).all()
    current_index = next((i for i, item in enumerate(siblings) if item.id == category.id), None)
    if current_index is None:
        flash('تعذر العثور على القسم ضمن قائمة الترتيب.', 'error')
        return redirect(url_for('admin'))
    target_index = current_index - 1 if direction == 'up' else current_index + 1
    if target_index < 0 or target_index >= len(siblings):
        flash('القسم موجود بالفعل عند هذا الطرف من القائمة.', 'info')
        return redirect(url_for('admin'))
    siblings[current_index], siblings[target_index] = siblings[target_index], siblings[current_index]
    try:
        # Re-number all siblings sequentially to keep ordering simple and reliable.
        for index, item in enumerate(siblings, start=1):
            item.sort_order = index * 10
        db.session.commit()
        flash('تم تغيير ترتيب القسم بنجاح.', 'success')
    except Exception:
        db.session.rollback()
        flash('تعذر تغيير ترتيب القسم. حاول مرة أخرى.', 'error')
    return redirect(url_for('admin'))


@app.route('/admin/add_subcategory', methods=['POST'])
@admin_required
def add_subcategory():
    name = request.form.get('subcategory_name', '').strip()
    parent_id = request.form.get('parent_id', type=int)
    parent = Category.query.filter_by(id=parent_id, parent_id=None).first() if parent_id else None
    if not name or not parent:
        flash('اختر قسماً رئيسياً وأدخل اسم القسم الفرعي.', 'error')
    elif Category.query.filter_by(name=name, parent_id=parent.id).first():
        flash('القسم الفرعي موجود مسبقاً.', 'error')
    else:
        try:
            image_url = save_uploaded_image('subcategory_image_file') or request.form.get('subcategory_image_url', '').strip()
        except ValueError as exc:
            flash(str(exc), 'error')
            return redirect(url_for('admin'))
        last_order = db.session.query(db.func.max(Category.sort_order)).filter_by(parent_id=parent.id).scalar()
        db.session.add(Category(name=name, parent_id=parent.id, image_url=image_url, description=request.form.get('subcategory_description', '').strip(), sort_order=(last_order or 0) + 1)); db.session.commit()
        flash('تم إنشاء القسم الفرعي بنجاح مع الصورة.', 'success')
    return redirect(url_for('admin'))

@app.route('/admin/reorder_services', methods=['POST'])
@admin_required
def reorder_services():
    data = request.get_json(silent=True) or {}
    ids = data.get('ids', [])
    if not isinstance(ids, list) or len(ids) > 1000:
        return jsonify(ok=False, error='قائمة ترتيب غير صالحة.'), 400
    try:
        ids = [int(x) for x in ids]
    except (TypeError, ValueError):
        return jsonify(ok=False, error='معرّفات المنتجات غير صالحة.'), 400
    if len(ids) != len(set(ids)):
        return jsonify(ok=False, error='يوجد منتج مكرر في القائمة.'), 400
    existing = {row.id for row in Service.query.filter(Service.id.in_(ids)).all()} if ids else set()
    if existing != set(ids):
        return jsonify(ok=False, error='بعض المنتجات لم تعد موجودة. حدّث الصفحة.'), 409
    for position, service_id in enumerate(ids):
        db.session.get(Service, service_id).sort_order = position
    db.session.commit()
    return jsonify(ok=True, message='تم حفظ ترتيب المنتجات بنجاح.')


@app.route('/admin/add_service', methods=['POST'])
@admin_required
def add_service():
    name=request.form.get('name','').strip(); category_id=request.form.get('category_id', type=int); category_name=request.form.get('category_name','').strip()
    if not name or (not category_id and not category_name): flash('أدخل اسم الخدمة واختر القسم الرئيسي أو الفرعي.', 'error'); return redirect(url_for('admin'))
    try:
        category_image = save_uploaded_image('category_image_file') or request.form.get('category_image_url','').strip()
        product_image = save_uploaded_image('image_file') or request.form.get('image_url','').strip()
    except ValueError as exc:
        flash(str(exc), 'error'); return redirect(url_for('admin'))
    cat=Category.query.get(category_id) if category_id else Category.query.filter_by(name=category_name).first()
    if not cat and category_name:
        cat=Category(name=category_name, image_url=category_image); db.session.add(cat); db.session.flush()
    if not cat:
        flash('القسم المحدد غير موجود.', 'error'); return redirect(url_for('admin'))
    if category_image: cat.image_url = category_image
    try:
        price = float(request.form.get('price_per_1000') or 0)
    except (TypeError, ValueError):
        flash('أدخل سعراً صحيحاً للمنتج.', 'error')
        return redirect(url_for('admin'))
    typ=request.form.get('service_type','manual')
    if typ not in ('manual', 'manual_quantity', 'smm', 'smm_fixed', 'smm_fixed_input', 'digital_no_fields'): typ = 'manual'
    minimum = request.form.get('min_quantity',type=int) or 1
    maximum = request.form.get('max_quantity',type=int) or 10000
    if price < 0 or minimum < 1 or maximum < minimum:
        flash('تحقق من السعر والحد الأدنى والأقصى للكمية.', 'error')
        return redirect(url_for('admin'))
    provider_id = request.form.get('api_provider_id', type=int) if typ in ('smm', 'smm_fixed', 'smm_fixed_input') else None
    api_service_id = request.form.get('api_service_id', '').strip() if typ in ('smm', 'smm_fixed', 'smm_fixed_input') else ''
    if typ in ('smm', 'smm_fixed', 'smm_fixed_input'):
        provider = SMMProvider.query.filter_by(id=provider_id).first() if provider_id else None
        if not provider or not api_service_id:
            flash('لإضافة منتج API، اختر المزوّد الصحيح وأدخل رقم المنتج/الخدمة الموجود لدى المزوّد.', 'error')
            return redirect(url_for('admin'))
        if not provider.is_active:
            flash('المزوّد المحدد غير مفعّل. فعّله من إدارة مزوّدي API أولاً.', 'error')
            return redirect(url_for('admin'))
    merchant_price=max(0.0, request.form.get('merchant_price', type=float) or 0.0)
    wholesale_price=max(0.0, request.form.get('wholesale_price', type=float) or 0.0)
    service=Service(name=name, category_id=cat.id, price=price, price_per_1000=price, merchant_price=merchant_price, wholesale_price=wholesale_price, discount_percent=max(0.0, min(100.0, request.form.get('discount_percent', type=float) or 0.0)), discount_active=(request.form.get('discount_active') == '1'), min_quantity=(minimum if typ in ('smm', 'manual_quantity') else 1), max_quantity=(maximum if typ in ('smm', 'manual_quantity') else 1), input_label=(request.form.get('input_label','').strip() if (request.form.get('requires_customer_input') == '1' or typ == 'smm_fixed_input') and typ != 'digital_no_fields' else ''), order_fields=json.dumps([x.strip() for x in request.form.get('order_fields','').splitlines() if x.strip()][:5] if (request.form.get('requires_customer_input') == '1' or typ == 'smm_fixed_input') and typ != 'digital_no_fields' else [], ensure_ascii=False), service_type=typ, api_provider_id=provider_id, api_service_id=api_service_id, requires_customer_input=((request.form.get('requires_customer_input') == '1' or typ == 'smm_fixed_input') and typ != 'digital_no_fields'), image_url=product_image, description=request.form.get('description','').strip(), extra_details=request.form.get('extra_details','').strip(), start_time=request.form.get('start_time','').strip(), is_available=(request.form.get('is_available', '1') == '1'))
    try:
        db.session.add(service)
        db.session.commit()
    except Exception:
        db.session.rollback()
        app.logger.exception('Failed to add store service')
        flash('تعذر إضافة المنتج بسبب خطأ في البيانات أو قاعدة البيانات. تحقق من الحقول وحاول مجدداً.', 'error')
        return redirect(url_for('admin'))
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.accept_mimetypes.best == 'application/json':
        return jsonify(ok=True, message='تمت إضافة المنتج بنجاح.', service_id=service.id)
    flash('تمت إضافة الخدمة.', 'success'); return redirect(url_for('admin#add-product'))

@app.route('/admin/update_service/<int:service_id>', methods=['POST'])
@admin_required
def update_service(service_id):
    service = Service.query.get_or_404(service_id)
    name = request.form.get('name', '').strip()
    category_id = request.form.get('category_id', type=int)
    category_name = request.form.get('category_name', '').strip()
    if not name or (not category_id and not category_name):
        flash('أدخل اسم المنتج واختر القسم.', 'error')
        return redirect(url_for('admin'))
    category = Category.query.get(category_id) if category_id else Category.query.filter_by(name=category_name).first()
    if not category and category_name:
        category = Category(name=category_name)
        db.session.add(category)
        db.session.flush()
    if not category:
        flash('القسم المحدد غير موجود.', 'error')
        return redirect(url_for('admin'))
    try:
        price = float(request.form.get('price_per_1000', '0'))
        minimum = int(request.form.get('min_quantity', '1'))
        maximum = int(request.form.get('max_quantity', '10000'))
    except (TypeError, ValueError):
        flash('تحقق من السعر والحد الأدنى والأقصى.', 'error')
        return redirect(url_for('admin'))
    typ = request.form.get('service_type', 'manual')
    if typ not in ('manual', 'manual_quantity', 'smm', 'smm_fixed', 'smm_fixed_input', 'digital_no_fields'): typ = 'manual'
    if price < 0 or minimum < 1 or maximum < minimum:
        flash('السعر يجب أن يكون موجباً، والحد الأقصى أكبر من أو يساوي الحد الأدنى.', 'error')
        return redirect(url_for('admin'))
    provider_id = request.form.get('api_provider_id', type=int) if typ in ('smm', 'smm_fixed', 'smm_fixed_input') else None
    api_service_id = request.form.get('api_service_id', '').strip() if typ in ('smm', 'smm_fixed', 'smm_fixed_input') else ''
    if typ in ('smm', 'smm_fixed', 'smm_fixed_input') and (not provider_id or not api_service_id):
        flash('اختر مزوّد API وأدخل رقم الخدمة للتلقائي SMM.', 'error')
        return redirect(url_for('admin'))
    service.name = name
    service.category_id = category.id
    service.price = price
    service.price_per_1000 = price
    service.merchant_price = max(0.0, request.form.get('merchant_price', type=float) or 0.0)
    service.wholesale_price = max(0.0, request.form.get('wholesale_price', type=float) or 0.0)
    service.discount_percent = max(0.0, min(100.0, request.form.get('discount_percent', type=float) or 0.0))
    service.discount_active = request.form.get('discount_active') == '1'
    service.min_quantity = minimum if typ in ('smm', 'manual_quantity') else 1
    service.max_quantity = maximum if typ in ('smm', 'manual_quantity') else 1
    service.input_label = request.form.get('input_label', '').strip() if (request.form.get('requires_customer_input') == '1' or typ == 'smm_fixed_input') and typ != 'digital_no_fields' else ''
    if 'order_fields' in request.form:
        service.order_fields = json.dumps([x.strip() for x in request.form.get('order_fields', '').splitlines() if x.strip()][:5], ensure_ascii=False)
    service.service_type = typ
    service.api_provider_id = provider_id
    service.api_service_id = api_service_id
    service.requires_customer_input = (request.form.get('requires_customer_input') == '1' or typ == 'smm_fixed_input') and typ != 'digital_no_fields'
    service.description = request.form.get('description', '').strip()
    service.extra_details = request.form.get('extra_details', '').strip()
    service.start_time = request.form.get('start_time', '').strip()
    service.is_available = request.form.get('is_available', '0') == '1'
    try:
        image = save_uploaded_image('image_file')
        if image: service.image_url = image
        elif request.form.get('image_url', '').strip(): service.image_url = request.form.get('image_url', '').strip()
    except ValueError as exc:
        flash(str(exc), 'error')
        return redirect(url_for('admin'))
    db.session.commit()
    flash('تم تحديث المنتج وإعداداته.', 'success')
    return redirect(url_for('admin'))

@app.route('/admin/toggle_service/<int:service_id>', methods=['POST'])
@admin_required
def toggle_service(service_id):
    service = Service.query.get_or_404(service_id)
    service.is_available = not service.is_available
    db.session.commit()
    flash('تم تحديث حالة توفر المنتج.', 'success')
    return redirect(url_for('admin'))

def _delete_service_preserving_history(service):
    """Remove a catalog item while retaining old orders and coupon/order history."""
    # Old orders keep their saved service_name and financial details.
    Order.query.filter_by(service_id=service.id).update({Order.service_id: None}, synchronize_session=False)
    CouponServiceAccess.query.filter_by(service_id=service.id).delete(synchronize_session=False)
    db.session.delete(service)

@app.route('/admin/delete_category', methods=['POST'])
@admin_required
def delete_category():
    cat=Category.query.get(request.form.get('category_id',type=int))
    if cat:
        # Delete child categories first, then their products. Preserve historical orders.
        pending = [cat]
        tree = []
        while pending:
            current = pending.pop()
            tree.append(current)
            pending.extend(list(current.subcategories))
        for item in reversed(tree):
            for service in list(item.services):
                _delete_service_preserving_history(service)
            db.session.delete(item)
        db.session.commit()
        flash('تم حذف القسم وأقسامه الفرعية ومنتجاته. بقي سجل الطلبات السابق محفوظاً.', 'success')
    return redirect('/admin/catalog/categories')

@app.route('/admin/delete_service', methods=['POST'])
@admin_required
def delete_service():
    service=Service.query.get(request.form.get('service_id',type=int))
    if service:
        _delete_service_preserving_history(service)
        db.session.commit()
        flash('تم حذف المنتج من المتجر مع الحفاظ على سجل الطلبات السابق.', 'success')
    return redirect('/admin/catalog/products')

@app.route('/admin/export_backup')
@admin_required
def export_backup():
    """Download a full ZIP backup while the public site is temporarily in maintenance."""
    from flask import Response, after_this_request

    previous_maintenance = session.pop('backup_maintenance_previous', get_site_setting('maintenance_mode', '0') == '1')
    _set_backup_maintenance(True)

    @after_this_request
    def restore_maintenance_after_download(response):
        try:
            _set_backup_maintenance(bool(previous_maintenance))
        except Exception:
            db.session.rollback()
            app.logger.exception('Could not restore maintenance mode after backup download')
        return response

    out = io.StringIO(newline='')
    writer = csv.writer(out)
    writer.writerow(['backup_format', 'owj_media_full_backup_v3'])
    writer.writerow(['table_name', 'row_json'])
    total = 0
    for mapper in sorted(db.Model.registry.mappers, key=lambda item: item.local_table.name):
        model = mapper.class_
        writer.writerow(['__table__', model.__tablename__])
        query = model.query.order_by(model.id) if hasattr(model, 'id') else model.query
        for obj in query.all():
            data = {}
            for column in mapper.columns:
                value = getattr(obj, column.key)
                if model.__tablename__ == 'site_setting' and getattr(obj, 'key', None) == 'maintenance_mode':
                    value = '1' if previous_maintenance else '0'
                if isinstance(value, datetime):
                    value = value.isoformat()
                data[column.key] = value
            writer.writerow([model.__tablename__, json.dumps(data, ensure_ascii=False, separators=(',', ':'))])
            total += 1

    csv_bytes = ('\ufeff' + out.getvalue()).encode('utf-8')
    files_manifest = {}
    archive_buffer = io.BytesIO()
    # Root-level public assets are served by /assets and are not inside static/.
    # Include them too, otherwise a restored site could lose its logo/favicon/banner.
    public_asset_names = set(_FLAT_PUBLIC_ASSETS) | {'favicon.ico', 'ynova-share-card-v10.webp'}
    with zipfile.ZipFile(archive_buffer, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        archive.writestr('backup.csv', csv_bytes)
        for asset_name in sorted(public_asset_names):
            asset_path = os.path.join(app.root_path, asset_name)
            if os.path.isfile(asset_path) and not os.path.islink(asset_path):
                with open(asset_path, 'rb') as asset_file:
                    content = asset_file.read()
                archive_name = 'public/' + asset_name
                archive.writestr(archive_name, content)
                files_manifest[archive_name] = hashlib.sha256(content).hexdigest()
        static_root = app.static_folder
        if os.path.isdir(static_root):
            for root, dirs, files in os.walk(static_root):
                dirs.sort()
                for filename in sorted(files):
                    full_path = os.path.join(root, filename)
                    if os.path.islink(full_path) or not os.path.isfile(full_path):
                        continue
                    relative = os.path.relpath(full_path, static_root).replace(os.sep, '/')
                    archive_name = 'static/' + relative
                    with open(full_path, 'rb') as image_file:
                        content = image_file.read()
                    archive.writestr(archive_name, content)
                    files_manifest[archive_name] = hashlib.sha256(content).hexdigest()
        manifest = {
            'format': 'nova_store_backup_zip_v1',
            'database_file': 'backup.csv',
            'static_folder': 'static/',
            'public_assets_folder': 'public/',
            'uploaded_files': len(files_manifest),
            'database_sha256': hashlib.sha256(csv_bytes).hexdigest(),
            'sha256': files_manifest,
        }
        archive.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2))

    return Response(archive_buffer.getvalue(), mimetype='application/zip', headers={
        'Content-Disposition': 'attachment; filename=nova_store_full_backup.zip',
        'Cache-Control': 'no-store'
    })


@app.route('/admin/import_backup', methods=['POST'])
@admin_required
def import_backup():
    """Restore ZIP backups including uploads; retain support for legacy CSV files."""
    from sqlalchemy import text
    from sqlalchemy.types import DateTime, Integer

    uploaded = request.files.get('backup_file')
    if not uploaded or not uploaded.filename:
        flash('اختر ملف النسخة الاحتياطية أولاً.', 'error')
        return redirect(url_for('admin_backup_page'))

    filename = uploaded.filename.lower()
    work_dir = None
    old_upload_dir = None
    uploads_swapped = False
    public_assets_previous = {}
    public_assets_written = []
    zip_upload_count = 0
    is_zip_backup = filename.endswith('.zip')
    previous_maintenance = session.pop('backup_maintenance_previous', get_site_setting('maintenance_mode', '0') == '1')
    _set_backup_maintenance(True)

    try:
        raw_file = uploaded.read()
        if not raw_file:
            raise ValueError('ملف النسخة الاحتياطية فارغ.')

        if is_zip_backup:
            work_dir = tempfile.mkdtemp(prefix='nova_restore_', dir=app.root_path)
            staged_static_dir = os.path.join(work_dir, 'static')
            staged_public_dir = os.path.join(work_dir, 'public')
            os.makedirs(staged_static_dir, exist_ok=True)
            os.makedirs(staged_public_dir, exist_ok=True)
            try:
                archive = zipfile.ZipFile(io.BytesIO(raw_file), 'r')
            except Exception:
                raise ValueError('ملف ZIP تالف أو غير صالح.')

            with archive:
                bad_member = archive.testzip()
                if bad_member:
                    raise ValueError('النسخة تالفة: فشل فحص أحد الملفات داخل ZIP.')
                names = archive.namelist()
                if len(names) > 10000:
                    raise ValueError('النسخة تحتوي عدداً كبيراً جداً من الملفات.')
                if len(set(names)) != len(names):
                    raise ValueError('النسخة تحتوي أسماء ملفات مكررة.')
                total_uncompressed = sum(info.file_size for info in archive.infolist())
                if total_uncompressed > 1024 * 1024 * 1024:
                    raise ValueError('حجم الملفات بعد فك الضغط يتجاوز الحد المسموح.')
                if 'backup.csv' not in names or 'manifest.json' not in names:
                    raise ValueError('ملف ZIP لا يحتوي قاعدة البيانات وملف التحقق المطلوبين.')
                try:
                    manifest = json.loads(archive.read('manifest.json').decode('utf-8'))
                except Exception:
                    raise ValueError('ملف التحقق داخل النسخة غير صالح.')
                if manifest.get('format') != 'nova_store_backup_zip_v1' or not isinstance(manifest.get('sha256'), dict):
                    raise ValueError('صيغة ZIP غير مدعومة أو ملف التحقق ناقص.')

                expected_hashes = manifest['sha256']
                for info in archive.infolist():
                    member = info.filename
                    if member.endswith('/'):
                        continue
                    normalized = posixpath.normpath(member)
                    if normalized.startswith('/') or normalized == '..' or normalized.startswith('../') or '\\' in member:
                        raise ValueError('النسخة تحتوي مسار ملف غير آمن.')
                    if member not in ('backup.csv', 'manifest.json') and not (member.startswith('static/') or member.startswith('public/')):
                        raise ValueError('النسخة تحتوي ملفات خارج مجلدي static و public المسموحين.')
                    if member.startswith('static/') or member.startswith('public/'):
                        prefix = 'static/' if member.startswith('static/') else 'public/'
                        relative = member[len(prefix):]
                        if not relative or any(part in ('', '.', '..') for part in relative.split('/')):
                            raise ValueError('النسخة تحتوي مسار ملف غير آمن.')
                        content = archive.read(info)
                        expected = expected_hashes.get(member)
                        if not expected or hashlib.sha256(content).hexdigest() != expected:
                            raise ValueError(f'فشل التحقق من سلامة الملف: {member}')
                        if prefix == 'static/':
                            destination = os.path.join(staged_static_dir, *relative.split('/'))
                        else:
                            if '/' in relative or relative not in (set(_FLAT_PUBLIC_ASSETS) | {'favicon.ico', 'ynova-share-card-v10.webp'}):
                                raise ValueError('النسخة تحتوي اسماً غير مسموح لأحد أصول الموقع العامة.')
                            destination = os.path.join(staged_public_dir, relative)
                        os.makedirs(os.path.dirname(destination), exist_ok=True)
                        with open(destination, 'wb') as output_file:
                            output_file.write(content)
                        zip_upload_count += 1
                file_names = {name for name in names if (name.startswith('static/') or name.startswith('public/')) and not name.endswith('/')}
                if len(file_names) != manifest.get('uploaded_files') or set(expected_hashes) != file_names:
                    raise ValueError('قائمة ملفات الوسائط في ملف التحقق لا تطابق محتويات ZIP.')
                csv_raw = archive.read('backup.csv')
                if hashlib.sha256(csv_raw).hexdigest() != manifest.get('database_sha256'):
                    raise ValueError('فشل التحقق من سلامة ملف قاعدة البيانات داخل ZIP.')
        elif filename.endswith('.csv'):
            csv_raw = raw_file
        else:
            raise ValueError('الصيغة المدعومة هي ZIP للنسخ الجديدة أو CSV للنسخ القديمة.')

        ignored_backup_columns = set()
        ignored_backup_tables = set()
        rows = list(csv.reader(io.StringIO(csv_raw.decode('utf-8-sig'))))
        if not rows or len(rows[0]) != 2 or rows[0][0] != 'backup_format' or rows[0][1] not in ('owj_media_full_backup_v2', 'owj_media_full_backup_v3'):
            raise ValueError('قاعدة البيانات داخل النسخة غير مدعومة أو غير مكتملة.')
        backup_version = rows[0][1]
        if len(rows) < 2 or rows[1] != ['table_name', 'row_json']:
            raise ValueError('ملف قاعدة البيانات غير مكتمل أو تنسيقه غير صحيح.')

        models_by_table = {mapper.local_table.name: mapper.class_ for mapper in db.Model.registry.mappers}
        grouped = {table: [] for table in models_by_table}
        declared_tables = set()
        for line_no, row in enumerate(rows[2:], start=3):
            if not row or all(not cell for cell in row):
                continue
            if backup_version == 'owj_media_full_backup_v3' and len(row) == 2 and row[0] == '__table__':
                if row[1] not in models_by_table:
                    ignored_backup_tables.add(row[1])
                else:
                    declared_tables.add(row[1])
                continue
            if len(row) != 2:
                raise ValueError(f'بيانات غير صالحة في السطر {line_no}.')
            table_name, raw_json = row
            if table_name not in models_by_table:
                ignored_backup_tables.add(table_name)
                continue
            try:
                data = json.loads(raw_json)
            except Exception:
                raise ValueError(f'تعذر قراءة سجل CSV في السطر {line_no}.')
            if not isinstance(data, dict):
                raise ValueError(f'سجل غير صالح في السطر {line_no}.')
            model = models_by_table[table_name]
            allowed_columns = {column.key for column in model.__table__.columns}
            unknown_columns = set(data) - allowed_columns
            if unknown_columns:
                ignored_backup_columns.update(f'{table_name}.{name}' for name in unknown_columns)
                data = {key: value for key, value in data.items() if key in allowed_columns}
            for column in model.__table__.columns:
                value = data.get(column.key)
                if value is not None and isinstance(column.type, DateTime) and isinstance(value, str):
                    data[column.key] = datetime.fromisoformat(value)
            grouped[table_name].append(data)

        # Site settings use an internal integer primary key that is not meaningful
        # across installations. Normalize by the stable unique setting key so an
        # older SQLite database cannot fail on reused IDs during restore.
        if 'site_setting' in grouped:
            settings_by_key = {}
            for setting in grouped['site_setting']:
                setting_key = str(setting.get('key') or '').strip()
                if not setting_key:
                    raise ValueError('تحتوي النسخة على إعداد موقع بدون مفتاح صالح.')
                settings_by_key[setting_key] = setting
            grouped['site_setting'] = list(settings_by_key.values())

        total_records = sum(len(items) for items in grouped.values())
        if total_records == 0:
            raise ValueError('الملف لا يحتوي أي سجلات لاستعادتها؛ لم يتم تغيير قاعدة البيانات.')
        if 'user' in models_by_table and not grouped.get('user'):
            raise ValueError('النسخة لا تحتوي حسابات مستخدمين؛ رفضت الاستعادة لحماية بيانات الموقع الحالية.')
        if backup_version == 'owj_media_full_backup_v3' and not declared_tables:
            raise ValueError('النسخة لا تحتوي تعريفات الجداول؛ لم يتم تغيير قاعدة البيانات.')

        ordered = []
        pending = set(models_by_table)
        while pending:
            ready = []
            for table in pending:
                deps = {fk.column.table.name for fk in models_by_table[table].__table__.foreign_keys
                        if fk.column.table.name in pending and fk.column.table.name != table}
                if not deps:
                    ready.append(table)
            if not ready:
                raise ValueError('تعذر تحديد ترتيب الجداول بسبب علاقة دائرية؛ لم يتم تغيير البيانات.')
            for table in sorted(ready):
                ordered.append(table)
                pending.remove(table)

        # Database changes and upload-folder swap are coordinated. If anything fails,
        # SQLAlchemy rolls back and the previous uploads folder is restored as well.
        with db.engine.begin() as connection:
            for table in reversed(ordered):
                connection.execute(text(f'DELETE FROM "{table}"'))
            for table in ordered:
                model = models_by_table[table]
                if not grouped[table]:
                    continue
                if table == 'site_setting' and db.engine.dialect.name == 'sqlite':
                    # Do not import SiteSetting.id from another database. SQLite
                    # may still have historical IDs/rows, so upsert on the stable
                    # unique key and let SQLite allocate the local integer ID.
                    setting_upsert = text(
                        'INSERT INTO "site_setting" ("key", "value") VALUES (:key, :value) '
                        'ON CONFLICT("key") DO UPDATE SET "value" = excluded."value"'
                    )
                    for setting in grouped[table]:
                        connection.execute(setting_upsert, {
                            'key': setting['key'],
                            'value': setting.get('value', '') or ''
                        })
                else:
                    connection.execute(model.__table__.insert(), grouped[table])
            mismatches = []
            for table in ordered:
                actual = connection.execute(text(f'SELECT COUNT(*) FROM "{table}"')).scalar_one()
                expected = len(grouped[table])
                if actual != expected:
                    mismatches.append(f'{table}: المتوقع {expected} / الموجود {actual}')
            if mismatches:
                raise ValueError('فشل التحقق من بعض الجداول: ' + '، '.join(mismatches[:5]))
            if db.engine.dialect.name == 'postgresql':
                for table in ordered:
                    model = models_by_table[table]
                    pk = next(iter(model.__table__.primary_key.columns), None)
                    if pk is not None and isinstance(pk.type, Integer):
                        connection.execute(text(
                            'SELECT setval(pg_get_serial_sequence(:table_name, :column_name), '
                            'GREATEST(COALESCE((SELECT MAX("' + pk.name + '") FROM "' + table + '"), 1), 1), true)'
                        ), {'table_name': table, 'column_name': pk.name})

            if is_zip_backup:
                current_upload_dir = app.static_folder
                os.makedirs(current_upload_dir, exist_ok=True)
                # Render may mount static/ on a different filesystem. Never rename the
                # mount point: copy its contents for rollback, then sync files in place.
                old_upload_dir = os.path.join(work_dir, 'static_previous')
                if os.path.isdir(current_upload_dir):
                    shutil.copytree(current_upload_dir, old_upload_dir, dirs_exist_ok=True)
                else:
                    os.makedirs(old_upload_dir, exist_ok=True)
                uploads_swapped = True

                def _clear_directory_contents(directory):
                    os.makedirs(directory, exist_ok=True)
                    for entry in os.scandir(directory):
                        path = entry.path
                        if entry.is_dir(follow_symlinks=False):
                            shutil.rmtree(path)
                        else:
                            os.unlink(path)

                def _copy_directory_contents(source, destination):
                    os.makedirs(destination, exist_ok=True)
                    for entry in os.scandir(source):
                        src_path = entry.path
                        dst_path = os.path.join(destination, entry.name)
                        if entry.is_dir(follow_symlinks=False):
                            shutil.copytree(src_path, dst_path, dirs_exist_ok=True)
                        elif entry.is_symlink():
                            # Do not restore symlinks from uploaded archives.
                            continue
                        else:
                            shutil.copy2(src_path, dst_path)

                _clear_directory_contents(current_upload_dir)
                _copy_directory_contents(os.path.join(work_dir, 'static'), current_upload_dir)

                # Restore root-level public assets while preserving rollback copies.
                staged_public = os.path.join(work_dir, 'public')
                for asset_name in os.listdir(staged_public):
                    if asset_name not in (set(_FLAT_PUBLIC_ASSETS) | {'favicon.ico', 'ynova-share-card-v10.webp'}):
                        continue
                    destination = os.path.join(app.root_path, asset_name)
                    if os.path.isfile(destination) and not os.path.islink(destination):
                        with open(destination, 'rb') as previous_file:
                            public_assets_previous[asset_name] = previous_file.read()
                    else:
                        public_assets_previous[asset_name] = None
                    shutil.copy2(os.path.join(staged_public, asset_name), destination)
                    public_assets_written.append(asset_name)

        nonempty_tables = sum(1 for items in grouped.values() if items)
        message = f'تمت استعادة قاعدة البيانات بنجاح: {total_records} سجلًا في {nonempty_tables} جداول.'
        if is_zip_backup:
            message += f' وتمت استعادة {zip_upload_count} ملف صورة/وسائط وأصول عامة (الشعار والأيقونات والبنرات) من static و public.'
        else:
            message += ' ملاحظة: هذه نسخة CSV قديمة ولا تحتوي الصور؛ استخدم نسخة ZIP الجديدة لتضمين الصور.'
        if ignored_backup_columns:
            sample = '، '.join(sorted(ignored_backup_columns)[:8])
            message += f' (تم تجاهل أعمدة قديمة: {sample}' + (' وغيرها' if len(ignored_backup_columns) > 8 else '') + ')'
        if ignored_backup_tables:
            sample = '، '.join(sorted(ignored_backup_tables)[:8])
            message += f' (تم تجاهل جداول غير موجودة: {sample}' + (' وغيرها' if len(ignored_backup_tables) > 8 else '') + ')'
        flash(message, 'success')
    except Exception as exc:
        db.session.rollback()
        for asset_name in public_assets_written:
            try:
                destination = os.path.join(app.root_path, asset_name)
                previous_content = public_assets_previous.get(asset_name)
                if previous_content is None:
                    if os.path.isfile(destination):
                        os.unlink(destination)
                else:
                    with open(destination, 'wb') as previous_file:
                        previous_file.write(previous_content)
            except Exception:
                app.logger.exception('Failed to roll back public asset after restore error: %s', asset_name)
        if uploads_swapped:
            try:
                current_upload_dir = app.static_folder
                if old_upload_dir and os.path.isdir(old_upload_dir):
                    os.makedirs(current_upload_dir, exist_ok=True)
                    for entry in os.scandir(current_upload_dir):
                        if entry.is_dir(follow_symlinks=False):
                            shutil.rmtree(entry.path)
                        else:
                            os.unlink(entry.path)
                    for entry in os.scandir(old_upload_dir):
                        if entry.is_dir(follow_symlinks=False):
                            shutil.copytree(entry.path, os.path.join(current_upload_dir, entry.name), dirs_exist_ok=True)
                        elif not entry.is_symlink():
                            shutil.copy2(entry.path, os.path.join(current_upload_dir, entry.name))
            except Exception:
                app.logger.exception('Failed to roll back uploaded files after restore error')
        flash('فشلت الاستعادة ولم تُعتمد أي تغييرات. السبب: ' + str(exc), 'error')
    finally:
        if work_dir and os.path.isdir(work_dir):
            shutil.rmtree(work_dir, ignore_errors=True)
        try:
            _set_backup_maintenance(bool(previous_maintenance))
        except Exception:
            db.session.rollback()
            app.logger.exception('Could not restore maintenance mode after backup restore')
    return redirect(url_for('admin_backup_page'))

with app.app_context():
    db.create_all()
    try:
        if 'sqlite' in app.config['SQLALCHEMY_DATABASE_URI']:
            existing_cols = {row[1] for row in db.session.execute(db.text('PRAGMA table_info(merchant_application)')).fetchall()}
        else:
            existing_cols = {row[0] for row in db.session.execute(db.text("SELECT column_name FROM information_schema.columns WHERE table_name='merchant_application'")).fetchall()}
        for col, definition in {'national_id_encrypted':"TEXT DEFAULT ''",'document_path':"VARCHAR(500) DEFAULT ''",'document_mime':"VARCHAR(80) DEFAULT ''",'verification_status':"VARCHAR(30) DEFAULT 'not_checked'",'verification_result':"TEXT DEFAULT ''",'verified_at':'TIMESTAMP'}.items():
            if col not in existing_cols:
                db.session.execute(db.text(f'ALTER TABLE merchant_application ADD COLUMN {col} {definition}'))
        db.session.commit()
    except Exception:
        db.session.rollback()

    # Prevent concurrent requests from redeeming the same coupon twice per account.
    # Existing historical data is preserved; if duplicates already exist, log and continue.
    try:
        db.session.execute(db.text('CREATE UNIQUE INDEX IF NOT EXISTS uq_coupon_use_per_user_idx ON coupon_use (coupon_id, user_id)'))
        db.session.commit()
    except Exception:
        db.session.rollback()
        app.logger.exception('Could not create coupon redemption uniqueness index; inspect existing coupon_use duplicates')
    try:
        from sqlalchemy import inspect
        user_columns = {column['name'] for column in inspect(db.engine).get_columns('user')}
        if 'firebase_uid' not in user_columns:
            db.session.execute(db.text('ALTER TABLE "user" ADD COLUMN firebase_uid VARCHAR(128)'))
        db.session.execute(db.text('CREATE UNIQUE INDEX IF NOT EXISTS uq_user_firebase_uid_idx ON "user" (firebase_uid)'))
        if 'loyalty_points' not in user_columns:
            db.session.execute(db.text('ALTER TABLE "user" ADD COLUMN loyalty_points INTEGER NOT NULL DEFAULT 0'))
        if 'referral_code' not in user_columns:
            db.session.execute(db.text('ALTER TABLE "user" ADD COLUMN referral_code VARCHAR(20)'))
        if 'referred_by_id' not in user_columns:
            db.session.execute(db.text('ALTER TABLE "user" ADD COLUMN referred_by_id INTEGER'))
        if 'referral_rewarded' not in user_columns:
            db.session.execute(db.text('ALTER TABLE "user" ADD COLUMN referral_rewarded BOOLEAN NOT NULL DEFAULT 0'))
        order_columns = {column['name'] for column in inspect(db.engine).get_columns('order')}
        if 'loyalty_awarded' not in order_columns:
            db.session.execute(db.text('ALTER TABLE "order" ADD COLUMN loyalty_awarded BOOLEAN NOT NULL DEFAULT 0'))
        db.session.commit()
    except Exception:
        db.session.rollback()
    # Add social username fields safely for existing installations.
    try:
        from sqlalchemy import inspect
        social_columns = {column['name'] for column in inspect(db.engine).get_columns('social_link')}
        if 'username' not in social_columns:
            db.session.execute(db.text("ALTER TABLE social_link ADD COLUMN username VARCHAR(120) DEFAULT ''"))
            db.session.commit()
    except Exception:
        db.session.rollback()
    # Add editable Arabic display names for imported GH Store packages.
    try:
        from sqlalchemy import inspect
        catalog_columns = {column['name'] for column in inspect(db.engine).get_columns('smm_catalog_service')}
        if 'display_name_ar' not in catalog_columns:
            db.session.execute(db.text("ALTER TABLE smm_catalog_service ADD COLUMN display_name_ar VARCHAR(240) DEFAULT ''"))
            db.session.commit()
    except Exception:
        db.session.rollback()
    # Create the requested employee account once; never overwrite an existing account/password.
    try:
        staff = User.query.filter_by(username='ali').first()
        if not staff:
            staff = User(username='ali', full_name='موظف YNOVA STORE', role='employee', balance_usd=0)
            staff.set_password('20102010aayyss')
            db.session.add(staff)
            db.session.commit()
        elif staff.role != 'admin' and staff.role != 'employee':
            staff.role = 'employee'
            db.session.commit()
    except Exception:
        db.session.rollback()
    # Store the remote provider's order ID so customer-facing status can be refreshed from the same API.
    try:
        from sqlalchemy import inspect
        service_columns = {column['name'] for column in inspect(db.engine).get_columns('service')}
        if 'merchant_price' not in service_columns:
            db.session.execute(db.text('ALTER TABLE service ADD COLUMN merchant_price FLOAT NOT NULL DEFAULT 0'))
        if 'wholesale_price' not in service_columns:
            db.session.execute(db.text('ALTER TABLE service ADD COLUMN wholesale_price FLOAT NOT NULL DEFAULT 0'))
        user_columns = {column['name'] for column in inspect(db.engine).get_columns('user')}
        if 'merchant_tier' not in user_columns:
            db.session.execute(db.text("ALTER TABLE \"user\" ADD COLUMN merchant_tier VARCHAR(20) NOT NULL DEFAULT 'merchant'"))
        if 'discount_percent' not in service_columns:
            db.session.execute(db.text('ALTER TABLE service ADD COLUMN discount_percent FLOAT NOT NULL DEFAULT 0'))
        if 'discount_active' not in service_columns:
            db.session.execute(db.text('ALTER TABLE service ADD COLUMN discount_active BOOLEAN NOT NULL DEFAULT FALSE'))
        coupon_access_columns = {column['name'] for column in inspect(db.engine).get_columns('coupon_service_access')}
        if 'final_price' not in coupon_access_columns:
            db.session.execute(db.text('ALTER TABLE coupon_service_access ADD COLUMN final_price FLOAT'))
        db.session.commit()
        order_columns = {column['name'] for column in inspect(db.engine).get_columns('order')}
        if 'provider_order_id' not in order_columns:
            db.session.execute(db.text("ALTER TABLE \"order\" ADD COLUMN provider_order_id VARCHAR(120) DEFAULT ''"))
        if 'delivery_details' not in order_columns:
            db.session.execute(db.text("ALTER TABLE \"order\" ADD COLUMN delivery_details TEXT DEFAULT ''"))
        # Safe additive order-management fields; never delete or rewrite existing order data.
        for col, definition in (
            ('admin_status_override', 'BOOLEAN NOT NULL DEFAULT FALSE'),
            ('refunded', 'BOOLEAN NOT NULL DEFAULT FALSE'),
            ('status_note', "TEXT DEFAULT ''"),
            ('provider_order_uuid', "VARCHAR(36) DEFAULT ''"),
        ):
            if col not in order_columns:
                db.session.execute(db.text(f'ALTER TABLE "order" ADD COLUMN {col} {definition}'))
        db.session.commit()
    except Exception:
        db.session.rollback()
    # Add Instagram/account username credentials without disturbing existing products.
    try:
        from sqlalchemy import inspect
        digital_columns = {column['name'] for column in inspect(db.engine).get_columns('digital_account_product')}
        if 'account_username' not in digital_columns:
            db.session.execute(db.text("ALTER TABLE digital_account_product ADD COLUMN account_username VARCHAR(240) DEFAULT ''"))
        if 'encrypted_username_password' not in digital_columns:
            db.session.execute(db.text("ALTER TABLE digital_account_product ADD COLUMN encrypted_username_password TEXT DEFAULT ''"))
        if 'platform' not in digital_columns:
            db.session.execute(db.text("ALTER TABLE digital_account_product ADD COLUMN platform VARCHAR(40) DEFAULT 'other'"))
        db.session.commit()
    except Exception:
        db.session.rollback()
    # Safe additive migration: configurable customer order fields.
    try:
        from sqlalchemy import inspect
        service_columns = {column['name'] for column in inspect(db.engine).get_columns('service')}
        if 'order_fields' not in service_columns:
            db.session.execute(db.text("ALTER TABLE service ADD COLUMN order_fields TEXT DEFAULT '[]'"))
            db.session.commit()
    except Exception:
        db.session.rollback()
    # Safe additive migration: admin-editable product start-time label.
    try:
        from sqlalchemy import inspect
        service_columns = {column['name'] for column in inspect(db.engine).get_columns('service')}
        if 'start_time' not in service_columns:
            db.session.execute(db.text("ALTER TABLE service ADD COLUMN start_time VARCHAR(180) DEFAULT ''"))
            db.session.commit()
    except Exception:
        db.session.rollback()
    # YNOVA STORE: additive product ordering migration; existing data and product dimensions stay untouched.
    try:
        from sqlalchemy import inspect
        service_columns = {column['name'] for column in inspect(db.engine).get_columns('service')}
        if 'sort_order' not in service_columns:
            db.session.execute(db.text('ALTER TABLE service ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0'))
            db.session.commit()
    except Exception:
        db.session.rollback()
    # Safe additive migration: separate customer-facing extra details from the red order notice.
    try:
        from sqlalchemy import inspect
        service_columns = {column['name'] for column in inspect(db.engine).get_columns('service')}
        if 'extra_details' not in service_columns:
            db.session.execute(db.text("ALTER TABLE service ADD COLUMN extra_details TEXT DEFAULT ''"))
        db.session.commit()
    except Exception:
        db.session.rollback()
    # Add merchant social profile URLs to existing databases.
    try:
        from sqlalchemy import inspect
        merchant_columns = {column['name'] for column in inspect(db.engine).get_columns('merchant_application')}
        merchant_additions = {
            'facebook_url': "VARCHAR(500) DEFAULT ''",
            'instagram_url': "VARCHAR(500) DEFAULT ''",
            'real_name': "VARCHAR(180) DEFAULT ''",
            'social_url': "VARCHAR(500) DEFAULT ''",
            'contact_phone': "VARCHAR(40) DEFAULT ''",
        }
        for col, definition in merchant_additions.items():
            if col not in merchant_columns:
                db.session.execute(db.text(f"ALTER TABLE merchant_application ADD COLUMN {col} {definition}"))
        db.session.commit()
    except Exception:
        db.session.rollback()
    # Safe additive migration: preserve all existing user accounts and data.
    try:
        from sqlalchemy import inspect
        user_columns = {column['name'] for column in inspect(db.engine).get_columns('user')}
        additions = [('is_banned', 'BOOLEAN DEFAULT FALSE'), ('ban_reason', "VARCHAR(500) DEFAULT ''"), ('ban_appeal', "TEXT DEFAULT ''"), ('appeal_status', "VARCHAR(30) DEFAULT ''"), ('is_trusted_merchant', 'BOOLEAN DEFAULT FALSE')]
        for column_name, definition in additions:
            if column_name not in user_columns:
                db.session.execute(db.text(f'ALTER TABLE "user" ADD COLUMN {column_name} {definition}'))
        db.session.commit()
    except Exception:
        db.session.rollback()
    # Add fields to existing databases without deleting user data.
    try:
        from sqlalchemy import inspect
        deposit_columns = {column['name'] for column in inspect(db.engine).get_columns('deposit_request')}
        if 'rejection_reason' not in deposit_columns:
            db.session.execute(db.text("ALTER TABLE deposit_request ADD COLUMN rejection_reason VARCHAR(500) DEFAULT ''"))
        if 'proof_image' not in deposit_columns:
            db.session.execute(db.text("ALTER TABLE deposit_request ADD COLUMN proof_image TEXT DEFAULT ''"))
        elif db.engine.dialect.name == 'postgresql':
            db.session.execute(db.text("ALTER TABLE deposit_request ALTER COLUMN proof_image TYPE TEXT"))
        if 'payment_method_name' not in deposit_columns:
            db.session.execute(db.text("ALTER TABLE deposit_request ADD COLUMN payment_method_name VARCHAR(120) DEFAULT ''"))
        db.session.commit()
    except Exception:
        db.session.rollback()
    # Add fields to existing SQLite databases without deleting user data.
    try:
        columns = {row[1] for row in db.session.execute(db.text('PRAGMA table_info(verification_request)')).fetchall()}
        for col, definition in [('gender', "VARCHAR(30) DEFAULT ''"), ('age', 'INTEGER DEFAULT 0'), ('rejection_reason', "VARCHAR(500) DEFAULT ''")]:
            if col not in columns:
                db.session.execute(db.text(f'ALTER TABLE verification_request ADD COLUMN {col} {definition}'))
        db.session.commit()
    except Exception:
        db.session.rollback()
    try:
        from sqlalchemy import inspect
        service_columns = {column['name'] for column in inspect(db.engine).get_columns('service')}
        if 'api_provider_id' not in service_columns:
            db.session.execute(db.text('ALTER TABLE service ADD COLUMN api_provider_id INTEGER'))
        if 'api_service_id' not in service_columns:
            db.session.execute(db.text("ALTER TABLE service ADD COLUMN api_service_id VARCHAR(80) DEFAULT ''"))
        if 'requires_customer_input' not in service_columns:
            db.session.execute(db.text('ALTER TABLE service ADD COLUMN requires_customer_input BOOLEAN NOT NULL DEFAULT TRUE'))
        db.session.commit()
    except Exception:
        db.session.rollback()
    try:
        from sqlalchemy import inspect
        category_columns = {column['name'] for column in inspect(db.engine).get_columns('category')}
        if 'parent_id' not in category_columns:
            db.session.execute(db.text('ALTER TABLE category ADD COLUMN parent_id INTEGER'))
        db.session.commit()
    except Exception:
        db.session.rollback()
    # Safe additive migration: ordering for main and subcategories.
    try:
        from sqlalchemy import inspect
        category_columns = {column['name'] for column in inspect(db.engine).get_columns('category')}
        if 'sort_order' not in category_columns:
            db.session.execute(db.text('ALTER TABLE category ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0'))
        db.session.commit()
        if 'description' not in category_columns:
            db.session.execute(db.text("ALTER TABLE category ADD COLUMN description TEXT DEFAULT ''"))
        db.session.commit()
    except Exception:
        db.session.rollback()
    try:
        from sqlalchemy import inspect
        catalog_columns = {column['name'] for column in inspect(db.engine).get_columns('smm_catalog_service')}
        if 'package_json' not in catalog_columns:
            db.session.execute(db.text("ALTER TABLE smm_catalog_service ADD COLUMN package_json TEXT DEFAULT '{}'"))
        provider_columns = {column['name'] for column in inspect(db.engine).get_columns('smm_provider')}
        for col in ('test_api_key', 'live_api_key', 'api_protocol'):
            if col not in provider_columns:
                db.session.execute(db.text(f"ALTER TABLE smm_provider ADD COLUMN {col} TEXT DEFAULT 'legacy'" if col == 'api_protocol' else f"ALTER TABLE smm_provider ADD COLUMN {col} TEXT DEFAULT ''"))
        db.session.commit()
    except Exception:
        db.session.rollback()
    # Never overwrite an existing administrator password during application startup.
    # A first-time administrator must be provisioned through environment variables.
    admin_user = User.query.filter_by(role='admin').order_by(User.id.asc()).first()
    if admin_user is None:
        admin_username = (os.environ.get('YNOVA_ADMIN_USER') or 'admin').strip() or 'admin'
        admin_password = os.environ.get('YNOVA_ADMIN_PASSWORD') or ''
        if not admin_password:
            raise RuntimeError('No administrator exists. Set YNOVA_ADMIN_USER and YNOVA_ADMIN_PASSWORD for first-time setup.')
        if User.query.filter_by(username=admin_username).first():
            raise RuntimeError('YNOVA_ADMIN_USER is already used by a non-admin account. Choose another username.')
        admin_user = User(username=admin_username, full_name='مدير YNOVA STORE', role='admin', balance_usd=0)
        admin_user.set_password(admin_password)
        db.session.add(admin_user)
    if Category.query.count() == 0:
        c1=Category(name='خدمات التواصل الاجتماعي'); c2=Category(name='شحن الألعاب'); db.session.add_all([c1,c2]); db.session.flush()
        db.session.add_all([
            Service(name='متابعون تجريبيون',category_id=c1.id,price=1.5,price_per_1000=1.5,min_quantity=10,max_quantity=10000,input_label='رابط الحساب أو المنشور',service_type='smm',description='خدمة تجريبية، عدّلها من لوحة الإدارة.'),
            Service(name='شحن ألعاب تجريبي',category_id=c2.id,price=2.0,price_per_1000=2.0,min_quantity=1,max_quantity=1,input_label='معرّف اللاعب ID',service_type='manual',description='خدمة تجريبية، عدّلها من لوحة الإدارة.')])
    db.session.commit()

if __name__ == '__main__':
    app.run(debug=os.environ.get('FLASK_DEBUG') == '1', host='0.0.0.0', port=int(os.environ.get('PORT', 5000)))
