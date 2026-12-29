from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, session, make_response, abort, send_file
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from flask_login import LoginManager, UserMixin, AnonymousUserMixin, login_user, logout_user, login_required, current_user
from flask_babel import Babel, gettext
from flask_wtf.csrf import CSRFProtect, CSRFError
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from datetime import date, datetime, timedelta
import os
import re
import time
import logging
from logging.handlers import RotatingFileHandler
from sqlalchemy import func, text, inspect, case
from sqlalchemy.orm import joinedload
from config import config
from urllib.parse import urlparse, urljoin

# Logger applicatif central : toutes les traces de demarrage et de runtime
# passent par ce logger plutot que par print(), pour permettre la rotation
# de fichier en production et l'horodatage cote stdout/stderr.
_log_level_name = os.environ.get('LOG_LEVEL', 'INFO').upper()
_log_level = getattr(logging, _log_level_name, logging.INFO)
logging.basicConfig(
    level=_log_level,
    format='%(asctime)s %(levelname)s [%(name)s] %(message)s',
    datefmt='%Y-%m-%dT%H:%M:%S',
)
logger = logging.getLogger('fcc_001')

# Créer l'application Flask avec chemins corrects
app = Flask(__name__, 
           template_folder='../presentation/templates',
           static_folder='../presentation/static')

# Configuration selon l'environnement
config_name = os.environ.get('FLASK_ENV', 'development')
app.config.from_object(config[config_name])

# Tester la connexion MySQL et basculer vers SQLite si nécessaire
def setup_database_config():
    """Configure la base de données avec test de connexion MariaDB"""
    # Si on a une URI MySQL configurée, essayer de s'y connecter
    if 'mysql' in app.config.get('SQLALCHEMY_DATABASE_URI', '').lower():
        try:
            import pymysql
            
            # Extraire les paramètres de connexion depuis la configuration
            DB_HOST = os.environ.get('DB_HOST', 'localhost')
            DB_PORT = int(os.environ.get('DB_PORT', '3306'))
            DB_NAME = os.environ.get('DB_NAME', 'fcc_001_db')
            DB_USER = os.environ.get('DB_USER', 'root')
            DB_PASSWORD = os.environ.get('DB_PASSWORD', '')

            # On ne logge pas le port ni le nom complet de la base pour limiter
            # l'utilite de ces logs en cas de fuite (audit M5).
            logger.info('Tentative de connexion MariaDB sur %s', DB_HOST)

            # Test de connexion direct
            connection = pymysql.connect(
                host=DB_HOST,
                port=DB_PORT,
                user=DB_USER,
                password=DB_PASSWORD,
                charset='utf8mb4'
            )
            
            # Créer la base de données si elle n'existe pas
            with connection.cursor() as cursor:
                cursor.execute(f"CREATE DATABASE IF NOT EXISTS {DB_NAME} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
                logger.info('Base de donnees verifiee/creee')

            connection.close()
            logger.info('Connexion MariaDB reussie')
            return  # Garder la configuration MySQL
            
        except Exception as e:
            # Ne pas basculer vers SQLite si MariaDB est explicitement configuré :
            # cela masquerait l'incident et pourrait écrire dans une base parallèle.
            mariadb_configured = bool(os.environ.get('DB_HOST') or os.environ.get('DATABASE_URL') or os.environ.get('DEV_DATABASE_URL'))
            if config_name == 'production' or mariadb_configured:
                logger.error('Echec de connexion MariaDB: %s', e)
                raise RuntimeError(
                    "Connexion MariaDB impossible. "
                    "Verifier DB_HOST, DB_PORT, DB_USER et DB_PASSWORD dans .env."
                ) from e
            logger.warning('Erreur de connexion a MariaDB: %s', e)
            logger.warning('Basculement vers SQLite (mode demonstration)')
            app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///fcc_001_demo.db'
    else:
        if config_name == 'production':
            logger.error('Aucune configuration MySQL detectee en production')
            raise RuntimeError(
                "Configuration MySQL/MariaDB manquante en production. "
                "Definir DATABASE_URL ou les variables DB_*."
            )
        logger.info('Aucune configuration MySQL detectee, utilisation de SQLite')
        app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///fcc_001_demo.db'

# Configurer la base de données
setup_database_config()

# Configuration des logs pour la production
if config_name == 'production':
    if not os.path.exists('logs'):
        os.mkdir('logs')
    
    file_handler = RotatingFileHandler('logs/app.log', maxBytes=10240000, backupCount=10)
    file_handler.setFormatter(logging.Formatter(
        '%(asctime)s %(levelname)s: %(message)s [in %(pathname)s:%(lineno)d]'
    ))
    file_handler.setLevel(logging.INFO)
    app.logger.addHandler(file_handler)
    app.logger.setLevel(logging.INFO)
    app.logger.info('FCC_001 Application de gestion d\'incidents démarrée')

# Initialiser SQLAlchemy et migrations après configuration
db = SQLAlchemy(app)
migrate = Migrate(app, db)

# Protection CSRF active sur toutes les routes mutantes (POST/PUT/PATCH/DELETE).
# Les formulaires HTML doivent inclure {{ csrf_token() }} ; les fetch doivent
# envoyer le header X-CSRFToken (utiliser le helper window.fcc.csrfFetch).
csrf = CSRFProtect(app)


@app.errorhandler(CSRFError)
def handle_csrf_error(e):
    """Reponse uniformisee en cas d'echec CSRF.

    JSON pour les requetes XHR/fetch (Accept: application/json), sinon HTML.
    """
    logger.warning('Echec CSRF sur %s depuis %s: %s', request.path, request.remote_addr, e.description)
    wants_json = (
        request.accept_mimetypes.best == 'application/json'
        or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or request.is_json
    )
    if wants_json:
        return jsonify({'ok': False, 'error': 'CSRF token missing or invalid'}), 400
    flash(gettext('La sesión de seguridad ha expirado. Vuelva a iniciar sesión.'), 'error')
    if current_user.is_authenticated:
        return redirect(request.referrer or url_for('dashboard'))
    return redirect(url_for('login'))

login_manager = LoginManager()

babel = Babel(app)

def get_locale():
    # 1. Si une langue est forcée dans l'URL
    if request.args.get('lang'):
        session['language'] = request.args.get('lang')
    # 2. Si une langue est stockée en session
    if 'language' in session:
        return session['language']
    # 3. Sinon, utiliser la langue préférée du navigateur
    return request.accept_languages.best_match(app.config['LANGUAGES'].keys()) or app.config['BABEL_DEFAULT_LOCALE']

# Configuration du sélecteur de locale pour Babel
babel.init_app(app, locale_selector=get_locale)

@app.context_processor
def inject_conf_vars():
    idle_timeout_seconds = int(app.config.get('SESSION_IDLE_TIMEOUT', timedelta(minutes=30)).total_seconds())
    warning_before_seconds = int(app.config.get('SESSION_WARNING_BEFORE', timedelta(minutes=2)).total_seconds())
    return {
        'LANGUAGES': app.config['LANGUAGES'],
        'CURRENT_LANGUAGE': session.get('language', app.config['BABEL_DEFAULT_LOCALE']),
        'moment': datetime,
        'current_time': datetime.now().strftime('%d/%m/%Y à %H:%M'),
        'app_name': app.config.get('APP_NAME', 'FCC_001'),
        'app_version': app.config.get('APP_VERSION', '2.0.0'),
        'SESSION_IDLE_TIMEOUT_SECONDS': idle_timeout_seconds,
        'SESSION_WARNING_BEFORE_SECONDS': warning_before_seconds,
        'bitrix_api_enabled': bitrix_api_enabled(),
    }

# Modèles de données
class Ciudad(db.Model):
    __tablename__ = 'ciudad'
    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(100), nullable=False, unique=True)

    def __repr__(self):
        return f'<Ciudad {self.nombre}>'


class Agencia(db.Model):
    __tablename__ = 'agencia'
    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(100), nullable=False)
    id_ciudad = db.Column(db.Integer, db.ForeignKey('ciudad.id'), nullable=False)
    ciudad = db.relationship('Ciudad', backref=db.backref('agencias', lazy=True))

    def __repr__(self):
        return f'<Agencia {self.nombre}>'


CATEGORIAS_CLIENTE = ('particular', 'corporativo')
CATEGORIA_CLIENTE_DEFAULT = 'particular'
CATEGORIA_CLIENTE_LABELS = {
    'particular': 'Particular',
    'corporativo': 'Corporativo',
}

CATEGORIAS_OPERATEUR = ('atencion_cliente', 'tecnico')
CATEGORIA_OPERATEUR_DEFAULT = 'atencion_cliente'
CATEGORIA_OPERATEUR_LABELS = {
    'atencion_cliente': 'Atención al cliente',
    'tecnico': 'Técnico',
}

ROLES_OPERATEUR = ('usuario', 'admin', 'superadmin')
ROLE_USUARIO = 'usuario'
ROLE_ADMIN = 'admin'
ROLE_SUPERADMIN = 'superadmin'
ROLE_LABELS = {
    'usuario': 'Usuario',
    'admin': 'Admin',
    'superadmin': 'SuperAdmin',
}
LEGACY_ADMIN_PROMOTION = 'PROMOTE_LEGACY_ADMIN'

MATERIAL_TIPOS = ('outillage', 'material_cliente')
MATERIAL_TIPO_LABELS = {
    'outillage': 'Herramientas',
    'material_cliente': 'Materiales de cliente',
}

SALIDA_ESTADOS = ('registrada', 'modificada')
SALIDA_ESTADO_LABELS = {
    'registrada': 'Registrada',
    'modificada': 'Modificada',
}

SALIDA_TIPOS = ('uso_interno', 'incidencia', 'instalacion')
SALIDA_TIPO_LABELS = {
    'uso_interno': 'Uso interno',
    'incidencia': 'Incidencia',
    'instalacion': 'Instalación',
}

INSTALACION_ESTADOS = ('en_curso', 'terminada')
INSTALACION_ESTADO_DEFAULT = 'en_curso'
INSTALACION_ESTADO_LABELS = {
    'en_curso': 'En curso',
    'terminada': 'Terminada',
}

INSTALACION_TIPOS = ('nueva', 'traslado')
INSTALACION_TIPO_DEFAULT = 'nueva'
INSTALACION_TIPO_LABELS = {
    'nueva': 'Nueva',
    'traslado': 'Traslado',
}

TRASLADO_ACCIONES = ('reutilizado', 'retirado')
TRASLADO_ACCION_LABELS = {
    'reutilizado': 'Reutilizado',
    'retirado': 'Retirado',
}

CORPORATIVO_NOM_KEYWORDS = (
    'ministerio', 'embajada', 'eglng', 'pnud', 'unrco', 'unge',
    'federacion', 'societe general', 'societe',
)


def normalize_categoria_cliente(value, default=CATEGORIA_CLIENTE_DEFAULT):
    if value in CATEGORIAS_CLIENTE:
        return value
    return default


def parse_categoria_filter(value):
    if value in CATEGORIAS_CLIENTE:
        return value
    return None


def nom_indica_corporativo(nom):
    if not nom:
        return False
    lower = nom.lower()
    return any(keyword in lower for keyword in CORPORATIVO_NOM_KEYWORDS)


def categoria_cliente_label(value):
    return CATEGORIA_CLIENTE_LABELS.get(value, CATEGORIA_CLIENTE_LABELS[CATEGORIA_CLIENTE_DEFAULT])


def normalize_categoria_operateur(value, default=CATEGORIA_OPERATEUR_DEFAULT):
    if value in CATEGORIAS_OPERATEUR:
        return value
    return default


def normalize_role(value, default=ROLE_USUARIO):
    if value in ROLES_OPERATEUR:
        return value
    return default


def categoria_operateur_label(value):
    return CATEGORIA_OPERATEUR_LABELS.get(value, CATEGORIA_OPERATEUR_LABELS[CATEGORIA_OPERATEUR_DEFAULT])


@app.context_processor
def inject_operateur_categoria_labels():
    return {
        'CATEGORIAS_OPERATEUR': CATEGORIAS_OPERATEUR,
        'CATEGORIA_OPERATEUR_LABELS': CATEGORIA_OPERATEUR_LABELS,
        'ROLES_OPERATEUR': ROLES_OPERATEUR,
        'ROLE_LABELS': ROLE_LABELS,
        'categoria_operateur_label': categoria_operateur_label,
        'MATERIAL_TIPO_LABELS': MATERIAL_TIPO_LABELS,
        'SALIDA_ESTADO_LABELS': SALIDA_ESTADO_LABELS,
        'SALIDA_TIPO_LABELS': SALIDA_TIPO_LABELS,
        'INSTALACION_ESTADO_LABELS': INSTALACION_ESTADO_LABELS,
        'INSTALACION_TIPO_LABELS': INSTALACION_TIPO_LABELS,
        'TRASLADO_ACCION_LABELS': TRASLADO_ACCION_LABELS,
    }


class Client(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    nom = db.Column(db.String(100), nullable=False)
    telephone = db.Column(db.String(100), nullable=False)
    adresse = db.Column(db.String(200), nullable=False)
    ville = db.Column(db.String(100), nullable=False)
    ip_router = db.Column(db.String(50), nullable=True)
    ip_antea = db.Column(db.String(50), nullable=True)
    username_radius = db.Column(db.String(100), nullable=True, index=True)
    id_ciudad = db.Column(db.Integer, db.ForeignKey('ciudad.id'), nullable=True)
    categoria = db.Column(db.String(20), nullable=False, default=CATEGORIA_CLIENTE_DEFAULT, index=True)
    radius_cache_json = db.Column(db.Text, nullable=True)
    radius_cache_at = db.Column(db.DateTime, nullable=True)
    id_operateur = db.Column(
        db.Integer, db.ForeignKey('operateur.id', ondelete='SET NULL'), nullable=True
    )
    id_operateur_modificacion = db.Column(
        db.Integer, db.ForeignKey('operateur.id', ondelete='SET NULL'), nullable=True
    )
    modifie_le = db.Column(db.DateTime, nullable=True)
    latitud = db.Column(db.Numeric(10, 7), nullable=True)
    longitud = db.Column(db.Numeric(10, 7), nullable=True)
    gps_actualizado_le = db.Column(db.DateTime, nullable=True)
    id_operateur_gps = db.Column(
        db.Integer, db.ForeignKey('operateur.id', ondelete='SET NULL'), nullable=True
    )
    ciudad_row = db.relationship('Ciudad', backref=db.backref('clients', lazy=True))
    incidents = db.relationship('Incident', backref='client', lazy=True)
    cree_par = db.relationship('Operateur', foreign_keys=[id_operateur])
    modifie_par = db.relationship('Operateur', foreign_keys=[id_operateur_modificacion])
    gps_actualizado_por = db.relationship('Operateur', foreign_keys=[id_operateur_gps])
    fotos_instalacion = db.relationship(
        'InstalacionFoto',
        foreign_keys='InstalacionFoto.id_client',
        backref='client',
        lazy=True,
        cascade='all, delete-orphan',
        order_by='InstalacionFoto.id',
    )

    @property
    def has_gps(self):
        return self.latitud is not None and self.longitud is not None

    @property
    def google_maps_url(self):
        if not self.has_gps:
            return None
        return f'https://www.google.com/maps?q={float(self.latitud)},{float(self.longitud)}'

    @property
    def google_maps_embed_url(self):
        if not self.has_gps:
            return None
        return (
            f'https://maps.google.com/maps?q={float(self.latitud)},{float(self.longitud)}'
            '&z=16&output=embed'
        )

    @property
    def sitio_activo(self):
        return next((s for s in (self.sitios or []) if s.activo), None)

    @property
    def sitios_anteriores(self):
        return [s for s in (self.sitios or []) if not s.activo]

    def __repr__(self):
        return f'<Client {self.nom}>'


class ClientSitio(db.Model):
    """Dirección física del cliente. Un solo sitio activo; los anteriores quedan como historial (traslados)."""
    __tablename__ = 'client_sitio'
    id = db.Column(db.Integer, primary_key=True)
    id_client = db.Column(
        db.Integer, db.ForeignKey('client.id', ondelete='CASCADE'), nullable=False, index=True
    )
    adresse = db.Column(db.String(200), nullable=False)
    ville = db.Column(db.String(100), nullable=False)
    latitud = db.Column(db.Numeric(10, 7), nullable=True)
    longitud = db.Column(db.Numeric(10, 7), nullable=True)
    gps_actualizado_le = db.Column(db.DateTime, nullable=True)
    id_operateur_gps = db.Column(
        db.Integer, db.ForeignKey('operateur.id', ondelete='SET NULL'), nullable=True
    )
    activo = db.Column(db.Boolean, nullable=False, default=True, index=True)
    desde = db.Column(db.Date, nullable=True)
    hasta = db.Column(db.Date, nullable=True)
    creado_le = db.Column(db.DateTime, nullable=False, default=datetime.now)

    client = db.relationship(
        'Client',
        backref=db.backref(
            'sitios', lazy=True, cascade='all, delete-orphan', order_by='ClientSitio.id.desc()'
        ),
    )
    gps_actualizado_por = db.relationship('Operateur', foreign_keys=[id_operateur_gps])
    fotos = db.relationship(
        'InstalacionFoto',
        foreign_keys='InstalacionFoto.id_sitio',
        backref='sitio',
        lazy=True,
        order_by='InstalacionFoto.id',
    )

    @property
    def has_gps(self):
        return self.latitud is not None and self.longitud is not None

    @property
    def google_maps_url(self):
        if not self.has_gps:
            return None
        return f'https://www.google.com/maps?q={float(self.latitud)},{float(self.longitud)}'

    def __repr__(self):
        return f'<ClientSitio client={self.id_client} activo={self.activo}>'


class Operateur(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    nom = db.Column(db.String(100), nullable=False)
    telephone = db.Column(db.String(20), nullable=False, index=True)
    email = db.Column(db.String(255), unique=True, nullable=True, index=True)
    mot_de_passe_hash = db.Column(db.String(255), nullable=False, default='')
    id_ciudad = db.Column(db.Integer, db.ForeignKey('ciudad.id'), nullable=False, default=1)
    id_agencia = db.Column(db.Integer, db.ForeignKey('agencia.id'), nullable=False, default=1)
    role = db.Column(db.String(20), nullable=False, default='usuario')
    categoria = db.Column(db.String(20), nullable=False, default=CATEGORIA_OPERATEUR_DEFAULT, index=True)
    avatar_url = db.Column(db.String(500), nullable=True)
    firma_url = db.Column(db.String(255), nullable=True)
    actif = db.Column(db.Boolean, nullable=False, default=True)
    cree_le = db.Column(db.DateTime, nullable=False, default=datetime.now)
    modifie_le = db.Column(db.DateTime, nullable=True)

    ciudad = db.relationship('Ciudad', backref=db.backref('operateurs', lazy=True))
    agencia = db.relationship('Agencia', backref=db.backref('operateurs', lazy=True))
    incidents = db.relationship(
        'Incident',
        backref='operateur',
        lazy=True,
        foreign_keys='Incident.id_operateur',
    )

    def is_superadmin(self):
        return (self.role or '') == ROLE_SUPERADMIN

    def is_admin(self):
        """Admin et SuperAdmin : materiales, instalaciones, fichas."""
        return (self.role or '') in (ROLE_ADMIN, ROLE_SUPERADMIN)

    @property
    def firma_src(self):
        """URL de la firma PNG, con marca de tiempo para evitar caché."""
        if not self.firma_url:
            return None
        if self.modifie_le:
            return f'{self.firma_url}?v={self.modifie_le.strftime("%Y%m%d%H%M%S")}'
        return self.firma_url

    @property
    def is_active(self):
        if self.actif is None:
            return True
        return bool(self.actif)

    def __repr__(self):
        return f'<Operateur {self.nom}>'


class AnonymousOperateur(AnonymousUserMixin):
    """Utilisateur non connecté : mêmes méthodes que Operateur pour les templates."""

    def is_admin(self):
        return False

    def is_superadmin(self):
        return False


login_manager.init_app(app)
login_manager.login_view = 'login'
login_manager.anonymous_user = AnonymousOperateur


@login_manager.user_loader
def load_user(user_id):
    if user_id is None:
        return None
    try:
        return db.session.get(Operateur, int(user_id))
    except (TypeError, ValueError):
        return None


def admin_required(view_fn):
    """Admin ou SuperAdmin (materiales, instalaciones, fichas)."""
    @wraps(view_fn)
    def wrapped(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_admin():
            abort(403)
        return view_fn(*args, **kwargs)
    return wrapped


def superadmin_required(view_fn):
    """Usuarios, trazabilidad et base de données."""
    @wraps(view_fn)
    def wrapped(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_superadmin():
            abort(403)
        return view_fn(*args, **kwargs)
    return wrapped


# Bootstrap et Font Awesome sont servis par l'application.
# Chart.js reste sur jsDelivr (Dashboard et détail d'informe).
# 'unsafe-inline' couvre les scripts et styles inline des templates.
_CSP_DIRECTIVES = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline'; "
    "font-src 'self' data:; "
    "img-src 'self' data: blob:; "
    "connect-src 'self'; "
    "frame-src 'self' https://www.google.com https://maps.google.com; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)


@app.after_request
def apply_security_headers(response):
    """Injecte les en-tetes HTTP de securite sur toutes les reponses.

    Couvre clickjacking (X-Frame-Options), MIME sniffing (X-Content-Type-Options),
    fuite de referer, geolocalisation/camera/micro indesirees, et XSS (CSP).
    HSTS n'est pose que si la requete a ete servie en HTTPS.
    """
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    response.headers.setdefault(
        'Permissions-Policy',
        'geolocation=(self), microphone=(), camera=(), payment=()',
    )
    response.headers.setdefault('Content-Security-Policy', _CSP_DIRECTIVES)
    if request.is_secure:
        response.headers.setdefault(
            'Strict-Transport-Security',
            'max-age=31536000; includeSubDomains',
        )
    if request.path.startswith('/static/'):
        response.headers['Cache-Control'] = 'public, max-age=604800'
    return response


def sees_all_movements():
    """Seul le superadmin traverse les agencias et les ciudades."""
    return current_user.is_authenticated and current_user.is_superadmin()


def apply_incident_visibility(query):
    """Règle 10.4 : superadmin voit tout.

    Admin et usuario ne voient que les incidencias de leur agencia
    dont le client est dans leur ciudad.
    """
    if sees_all_movements():
        return query

    same_agency_ids = db.session.query(Operateur.id).filter(
        Operateur.id_agencia == current_user.id_agencia
    )
    return query.filter(
        Incident.id_operateur.in_(same_agency_ids),
        Incident.client.has(id_ciudad=current_user.id_ciudad),
    )


def user_can_access_client(client):
    """Clients partagés : tout utilisateur connecté consulte n'importe quel client."""
    return client is not None


def client_in_movement_ciudad(client):
    """Un mouvement (incidencia, salida, instalación) reste dans la ciudad de l'utilisateur."""
    if client is None:
        return False
    if sees_all_movements():
        return True
    return client.id_ciudad == current_user.id_ciudad


def require_client_visible(client):
    if not user_can_access_client(client):
        abort(403)


def scoped_clients_query():
    return Client.query


def ciudades_for_current_user():
    return Ciudad.query.order_by(Ciudad.nombre).all()


def user_can_access_incident(incident):
    """True si l'utilisateur courant peut consulter cet incident (règle 10.4)."""
    q = Incident.query.filter(Incident.id == incident.id)
    q = apply_incident_visibility(q)
    return q.first() is not None


def user_can_modify_incident(incident):
    """Toute personne qui peut consulter l'incidencia peut la modifier (règle 10.4).

    La propriété (`id_operateur`) reste au créateur : l'édition trace
    seulement `id_operateur_modificacion` / `modifie_le`.
    """
    return user_can_access_incident(incident)


def user_can_delete_incident(incident):
    """Créateur de l'incident ou administrateur."""
    return current_user.is_admin() or incident.id_operateur == current_user.id


class Incident(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    id_client = db.Column(db.Integer, db.ForeignKey('client.id'), nullable=False)
    intitule = db.Column(db.String(200), nullable=False)
    observations = db.Column(db.Text)
    status = db.Column(db.String(20), nullable=False, default='Pendiente')  # Résolut, En atente, Bitrix
    ref_bitrix = db.Column(db.String(10), nullable=True)  # Ref Bitrix (hasta 10 cifras) - visible si status=Bitrix
    bitrix_task_status = db.Column(db.String(2), nullable=True)
    bitrix_status_label = db.Column(db.String(80), nullable=True)
    bitrix_status_emoji = db.Column(db.String(10), nullable=True)
    bitrix_responsible = db.Column(db.String(120), nullable=True)
    bitrix_fetched_at = db.Column(db.DateTime, nullable=True)
    bitrix_fetch_locked = db.Column(db.Boolean, nullable=False, default=False)
    bitrix_deadline = db.Column(db.DateTime, nullable=True)
    bitrix_created_at = db.Column(db.DateTime, nullable=True)
    bitrix_closed_at = db.Column(db.DateTime, nullable=True)
    bitrix_changed_at = db.Column(db.DateTime, nullable=True)
    bitrix_priority = db.Column(db.String(2), nullable=True)
    bitrix_moved_at = db.Column(db.DateTime, nullable=True)
    bitrix_last_error = db.Column(db.String(255), nullable=True)
    id_operateur = db.Column(db.Integer, db.ForeignKey('operateur.id'), nullable=False)
    date_heure = db.Column(db.DateTime, nullable=False, default=datetime.now)
    id_operateur_modificacion = db.Column(
        db.Integer, db.ForeignKey('operateur.id', ondelete='SET NULL'), nullable=True
    )
    modifie_le = db.Column(db.DateTime, nullable=True)

    modifie_par = db.relationship('Operateur', foreign_keys=[id_operateur_modificacion])

    comentarios = db.relationship(
        'IncidentComentario',
        back_populates='incident',
        lazy='dynamic',
        cascade='all, delete-orphan',
    )

    def __repr__(self):
        return f'<Incident {self.intitule}>'


class IncidentComentario(db.Model):
    __tablename__ = 'incident_comentario'
    id = db.Column(db.Integer, primary_key=True)
    id_incident = db.Column(db.Integer, db.ForeignKey('incident.id', ondelete='CASCADE'), nullable=False, index=True)
    id_operateur = db.Column(db.Integer, db.ForeignKey('operateur.id', ondelete='SET NULL'), nullable=True)
    contenido = db.Column(db.String(1000), nullable=False)
    creado_en = db.Column(db.DateTime, nullable=False, default=datetime.now)

    incident = db.relationship('Incident', back_populates='comentarios')
    operateur = db.relationship('Operateur', backref=db.backref('incident_comentarios', lazy=True))


class IncidentEstadoHistorial(db.Model):
    """Historique horodaté des changements de statut FCC d'une incidencia."""
    __tablename__ = 'incident_estado_historial'
    id = db.Column(db.Integer, primary_key=True)
    id_incident = db.Column(db.Integer, db.ForeignKey('incident.id', ondelete='CASCADE'), nullable=False, index=True)
    estado_anterior = db.Column(db.String(20), nullable=True)
    estado_nuevo = db.Column(db.String(20), nullable=False)
    id_operateur = db.Column(db.Integer, db.ForeignKey('operateur.id', ondelete='SET NULL'), nullable=True, index=True)
    cambiado_en = db.Column(db.DateTime, nullable=False, default=datetime.now, index=True)
    ref_bitrix = db.Column(db.String(10), nullable=True)

    incident = db.relationship('Incident', backref=db.backref('estado_historial', lazy=True, cascade='all, delete-orphan'))
    operateur = db.relationship('Operateur', backref=db.backref('estado_cambios', lazy=True))


def record_incident_estado_change(
    incident,
    estado_anterior,
    estado_nuevo,
    id_operateur=None,
    ref_bitrix=None,
    cambiado_en=None,
):
    """Ajoute une ligne d'historique de statut (à committer avec la transaction courante)."""
    if not incident or not estado_nuevo:
        return None
    row = IncidentEstadoHistorial(
        id_incident=incident.id,
        estado_anterior=estado_anterior,
        estado_nuevo=estado_nuevo,
        id_operateur=id_operateur,
        cambiado_en=cambiado_en or datetime.now(),
        ref_bitrix=(ref_bitrix or None),
    )
    db.session.add(row)
    return row


class IncidentNotification(db.Model):
    __tablename__ = 'incident_notification'
    id = db.Column(db.Integer, primary_key=True)
    id_incident = db.Column(db.Integer, db.ForeignKey('incident.id', ondelete='CASCADE'), nullable=False, index=True)
    id_destinataire = db.Column(db.Integer, db.ForeignKey('operateur.id', ondelete='CASCADE'), nullable=False, index=True)
    id_auteur = db.Column(db.Integer, db.ForeignKey('operateur.id', ondelete='SET NULL'), nullable=True, index=True)
    message = db.Column(db.String(255), nullable=False)
    lue = db.Column(db.Boolean, nullable=False, default=False, index=True)
    cree_le = db.Column(db.DateTime, nullable=False, default=datetime.now, index=True)
    lue_le = db.Column(db.DateTime, nullable=True)

    incident = db.relationship('Incident', backref=db.backref('notifications', lazy=True, cascade='all, delete-orphan'))
    destinataire = db.relationship('Operateur', foreign_keys=[id_destinataire], backref=db.backref('incident_notifications', lazy=True))
    auteur = db.relationship('Operateur', foreign_keys=[id_auteur])


class Material(db.Model):
    __tablename__ = 'material'
    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(120), nullable=False)
    descripcion = db.Column(db.Text, nullable=True)
    modelo = db.Column(db.String(100), nullable=True)
    foto = db.Column(db.String(255), nullable=True)
    tipo = db.Column(db.String(30), nullable=False, index=True)
    activo = db.Column(db.Boolean, nullable=False, default=True)
    creado_le = db.Column(db.DateTime, nullable=False, default=datetime.now)
    modificado_le = db.Column(db.DateTime, nullable=True)

    lineas = db.relationship('MaterialSalidaLinea', backref='material', lazy=True)

    __table_args__ = (
        db.UniqueConstraint('nombre', 'tipo', name='uq_material_nombre_tipo'),
    )

    def __repr__(self):
        return f'<Material {self.nombre}>'


class MaterialSalida(db.Model):
    __tablename__ = 'material_salida'
    id = db.Column(db.Integer, primary_key=True)
    fecha = db.Column(db.Date, nullable=False, index=True)
    id_tecnico = db.Column(db.Integer, db.ForeignKey('operateur.id'), nullable=False, index=True)
    id_client = db.Column(db.Integer, db.ForeignKey('client.id'), nullable=True, index=True)
    estado = db.Column(db.String(20), nullable=False, default='registrada')
    id_operateur_registro = db.Column(db.Integer, db.ForeignKey('operateur.id'), nullable=False)
    fecha_registro = db.Column(db.DateTime, nullable=False, default=datetime.now)
    id_operateur_modificacion = db.Column(db.Integer, db.ForeignKey('operateur.id'), nullable=True)
    fecha_modificacion = db.Column(db.DateTime, nullable=True)
    observaciones = db.Column(db.Text, nullable=True)
    tipo_salida = db.Column(db.String(20), nullable=False, default='uso_interno', index=True)
    id_instalacion = db.Column(
        db.Integer, db.ForeignKey('instalacion.id', ondelete='SET NULL'), nullable=True, index=True
    )

    tecnico = db.relationship('Operateur', foreign_keys=[id_tecnico], backref=db.backref('salidas_tecnico', lazy=True))
    client = db.relationship('Client', backref=db.backref('salidas_material', lazy=True))
    registrado_por = db.relationship('Operateur', foreign_keys=[id_operateur_registro])
    modificado_por = db.relationship('Operateur', foreign_keys=[id_operateur_modificacion])
    lineas = db.relationship(
        'MaterialSalidaLinea',
        backref='salida',
        lazy=True,
        cascade='all, delete-orphan',
    )
    fotos_instalacion = db.relationship(
        'InstalacionFoto',
        foreign_keys='InstalacionFoto.id_salida',
        backref='salida',
        lazy=True,
        order_by='InstalacionFoto.id',
    )

    def __repr__(self):
        return f'<MaterialSalida {self.id}>'


MAX_INSTALACION_FOTOS = 10


class InstalacionFoto(db.Model):
    __tablename__ = 'instalacion_foto'
    id = db.Column(db.Integer, primary_key=True)
    id_client = db.Column(
        db.Integer, db.ForeignKey('client.id', ondelete='CASCADE'), nullable=True, index=True
    )
    id_salida = db.Column(
        db.Integer, db.ForeignKey('material_salida.id', ondelete='SET NULL'), nullable=True, index=True
    )
    id_sitio = db.Column(
        db.Integer, db.ForeignKey('client_sitio.id', ondelete='CASCADE'), nullable=True, index=True
    )
    fichier = db.Column(db.String(255), nullable=False)
    id_operateur = db.Column(db.Integer, db.ForeignKey('operateur.id', ondelete='SET NULL'), nullable=True)
    creado_le = db.Column(db.DateTime, nullable=False, default=datetime.now)

    operateur = db.relationship('Operateur', foreign_keys=[id_operateur])

    @property
    def filename(self):
        if not self.fichier:
            return None
        return self.fichier.rsplit('/', 1)[-1]

    def __repr__(self):
        return f'<InstalacionFoto client={self.id_client} {self.fichier}>'


class MaterialSalidaLinea(db.Model):
    __tablename__ = 'material_salida_linea'
    id = db.Column(db.Integer, primary_key=True)
    id_salida = db.Column(db.Integer, db.ForeignKey('material_salida.id', ondelete='CASCADE'), nullable=False, index=True)
    id_material = db.Column(db.Integer, db.ForeignKey('material.id'), nullable=False)
    cantidad = db.Column(db.Integer, nullable=False)

    def __repr__(self):
        return f'<MaterialSalidaLinea salida={self.id_salida} material={self.id_material}>'


class Instalacion(db.Model):
    """Intervención en un sitio del cliente (nueva o traslado). El material sale por MaterialSalida."""
    __tablename__ = 'instalacion'
    id = db.Column(db.Integer, primary_key=True)
    id_client = db.Column(
        db.Integer, db.ForeignKey('client.id', ondelete='CASCADE'), nullable=False, index=True
    )
    id_sitio = db.Column(
        db.Integer, db.ForeignKey('client_sitio.id', ondelete='SET NULL'), nullable=True, index=True
    )
    id_sitio_origen = db.Column(
        db.Integer, db.ForeignKey('client_sitio.id', ondelete='SET NULL'), nullable=True
    )
    tipo = db.Column(db.String(20), nullable=False, default=INSTALACION_TIPO_DEFAULT, index=True)
    estado = db.Column(db.String(20), nullable=False, default=INSTALACION_ESTADO_DEFAULT, index=True)
    fecha = db.Column(db.Date, nullable=False, index=True)
    id_tecnico = db.Column(db.Integer, db.ForeignKey('operateur.id'), nullable=False, index=True)
    observaciones = db.Column(db.Text, nullable=True)
    id_operateur_registro = db.Column(db.Integer, db.ForeignKey('operateur.id'), nullable=False)
    fecha_registro = db.Column(db.DateTime, nullable=False, default=datetime.now)
    id_operateur_modificacion = db.Column(db.Integer, db.ForeignKey('operateur.id'), nullable=True)
    fecha_modificacion = db.Column(db.DateTime, nullable=True)
    terminada_le = db.Column(db.DateTime, nullable=True)
    id_operateur_terminada = db.Column(db.Integer, db.ForeignKey('operateur.id'), nullable=True)

    client = db.relationship(
        'Client',
        backref=db.backref(
            'instalaciones', lazy=True, cascade='all, delete-orphan',
            order_by='[Instalacion.fecha.desc(), Instalacion.id.desc()]',
        ),
    )
    sitio = db.relationship('ClientSitio', foreign_keys=[id_sitio])
    sitio_origen = db.relationship('ClientSitio', foreign_keys=[id_sitio_origen])
    tecnico = db.relationship('Operateur', foreign_keys=[id_tecnico])
    registrado_por = db.relationship('Operateur', foreign_keys=[id_operateur_registro])
    modificado_por = db.relationship('Operateur', foreign_keys=[id_operateur_modificacion])
    terminada_por = db.relationship('Operateur', foreign_keys=[id_operateur_terminada])
    salidas = db.relationship(
        'MaterialSalida',
        foreign_keys='MaterialSalida.id_instalacion',
        backref='instalacion',
        lazy=True,
        order_by='MaterialSalida.id',
    )
    lineas_traslado = db.relationship(
        'InstalacionTrasladoLinea',
        backref='instalacion',
        lazy=True,
        cascade='all, delete-orphan',
        order_by='InstalacionTrasladoLinea.id',
    )

    @property
    def lineas_material(self):
        return [linea for salida in (self.salidas or []) for linea in (salida.lineas or [])]

    def __repr__(self):
        return f'<Instalacion {self.id} {self.tipo} {self.estado}>'


class InstalacionTrasladoLinea(db.Model):
    """Material existente reutilizado o retirado durante un traslado."""
    __tablename__ = 'instalacion_traslado_linea'
    id = db.Column(db.Integer, primary_key=True)
    id_instalacion = db.Column(
        db.Integer, db.ForeignKey('instalacion.id', ondelete='CASCADE'), nullable=False, index=True
    )
    id_material = db.Column(db.Integer, db.ForeignKey('material.id'), nullable=False)
    cantidad = db.Column(db.Integer, nullable=False)
    accion = db.Column(db.String(20), nullable=False)

    material = db.relationship('Material')

    def __repr__(self):
        return f'<InstalacionTrasladoLinea inst={self.id_instalacion} {self.accion}>'


class AuditLog(db.Model):
    __tablename__ = 'audit_log'
    id = db.Column(db.Integer, primary_key=True)
    id_operateur = db.Column(db.Integer, db.ForeignKey('operateur.id', ondelete='SET NULL'), nullable=True)
    action = db.Column(db.String(50), nullable=False)
    detail = db.Column(db.Text, nullable=True)
    ip_address = db.Column(db.String(45), nullable=True)
    date_heure = db.Column(db.DateTime, nullable=False, default=datetime.now)

    operateur = db.relationship('Operateur', backref=db.backref('audit_logs', lazy=True))


APRECIACION_TEXTO_MAX = 120


class ApreciacionDia(db.Model):
    """Nota de un día, fijada a la ciudad y la agencia del registro."""
    __tablename__ = 'apreciacion_dia'
    __table_args__ = (
        db.UniqueConstraint(
            'fecha', 'id_ciudad', 'id_agencia',
            name='uq_apreciacion_dia_fecha_ciudad_agencia',
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    fecha = db.Column(db.Date, nullable=False, index=True)
    texto = db.Column(db.String(APRECIACION_TEXTO_MAX), nullable=False)
    id_operateur = db.Column(db.Integer, db.ForeignKey('operateur.id', ondelete='SET NULL'), nullable=True, index=True)
    id_ciudad = db.Column(db.Integer, db.ForeignKey('ciudad.id'), nullable=True, index=True)
    id_agencia = db.Column(db.Integer, db.ForeignKey('agencia.id'), nullable=True, index=True)
    creado_en = db.Column(db.DateTime, nullable=False, default=datetime.now)
    modificado_en = db.Column(db.DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)

    operateur = db.relationship('Operateur', backref=db.backref('apreciaciones_dia', lazy=True))
    ciudad = db.relationship('Ciudad')
    agencia = db.relationship('Agencia')

    def __repr__(self):
        return f'<ApreciacionDia {self.fecha} ciudad={self.id_ciudad} agencia={self.id_agencia}>'


MENSAJE_INFO_TEXTO_MAX = 400
MENSAJE_INFO_TIPOS = ('problema', 'informacion')
MENSAJE_INFO_TIPO_DEFAULT = 'problema'


class MensajeInfo(db.Model):
    """Anuncio único de la cabecera. Lo ven todos los usuarios si está activo."""
    __tablename__ = 'mensaje_info'

    id = db.Column(db.Integer, primary_key=True)
    texto = db.Column(db.String(MENSAJE_INFO_TEXTO_MAX), nullable=False, default='')
    tipo = db.Column(db.String(20), nullable=False, default=MENSAJE_INFO_TIPO_DEFAULT)
    activo = db.Column(db.Boolean, nullable=False, default=False)
    id_operateur = db.Column(
        db.Integer,
        db.ForeignKey('operateur.id', ondelete='SET NULL'),
        nullable=True,
    )
    modificado_en = db.Column(db.DateTime, nullable=False, default=datetime.now)

    operateur = db.relationship('Operateur')

    def __repr__(self):
        return f'<MensajeInfo activo={self.activo}>'


def normalize_mensaje_info_texto(value):
    return ' '.join(str(value or '').split())


def normalize_mensaje_info_tipo(value, default=MENSAJE_INFO_TIPO_DEFAULT):
    if value in MENSAJE_INFO_TIPOS:
        return value
    return default


def mensaje_info_row():
    return db.session.query(MensajeInfo).order_by(MensajeInfo.id.asc()).first()


def mensaje_info_visible():
    """Texte et type du message actif. Vide et « problema » s'il n'y a rien à montrer."""
    try:
        row = mensaje_info_row()
    except Exception:
        db.session.rollback()
        return '', MENSAJE_INFO_TIPO_DEFAULT
    if row is None or not row.activo:
        return '', MENSAJE_INFO_TIPO_DEFAULT
    return normalize_mensaje_info_texto(row.texto), normalize_mensaje_info_tipo(row.tipo)


def mensaje_info_visible_texto():
    texto, _tipo = mensaje_info_visible()
    return texto


def apply_apreciacion_visibility(query, ciudad_id=None, agencia_id=None):
    """Superadmin voit tout (filtre dashboard si présent).

    Admin et usuario ne voient que les notes de leur ciudad et de leur agencia.
    Une note sans périmètre (créateur absent) reste visible du seul superadmin.
    """
    if not current_user.is_authenticated:
        return query.filter(ApreciacionDia.id.is_(None))
    if not sees_all_movements():
        return query.filter(
            ApreciacionDia.id_ciudad == current_user.id_ciudad,
            ApreciacionDia.id_agencia == current_user.id_agencia,
        )
    if ciudad_id:
        query = query.filter(ApreciacionDia.id_ciudad == ciudad_id)
    if agencia_id:
        query = query.filter(ApreciacionDia.id_agencia == agencia_id)
    return query


def apreciacion_write_scope(ciudad_id=None, agencia_id=None):
    """Paire figée à l'écriture.

    Admin : sa ciudad et son agencia. Superadmin : la paire filtrée si les
    deux sont choisis et cohérents, sinon la sienne.
    """
    if not sees_all_movements():
        return current_user.id_ciudad, current_user.id_agencia
    if ciudad_id and agencia_id:
        agencia = db.session.get(Agencia, agencia_id)
        if agencia is not None and agencia.id_ciudad == ciudad_id:
            return ciudad_id, agencia_id
    return current_user.id_ciudad, current_user.id_agencia


def apreciacion_lugar(row):
    ciudad = row.ciudad.nombre if row.ciudad else ''
    agencia = row.agencia.nombre if row.agencia else ''
    return ciudad, agencia


def apreciacion_api_item(row):
    ciudad, agencia = apreciacion_lugar(row)
    return {'texto': row.texto, 'ciudad': ciudad, 'agencia': agencia}


def join_apreciaciones_texto(rows):
    """Un texte pour la courbe. Plusieurs agences le même jour : préfixe lieu."""
    if not rows:
        return None
    if len(rows) == 1:
        return rows[0].texto
    parts = []
    for row in rows:
        ciudad, agencia = apreciacion_lugar(row)
        where = ' · '.join(part for part in (ciudad, agencia) if part)
        parts.append(f'{where}: {row.texto}' if where else row.texto)
    return ' | '.join(parts)


def write_audit(action, id_operateur=None, detail=None):
    """Enregistre une ligne dans audit_log (best-effort, ne lève pas vers l'utilisateur)."""
    try:
        row = AuditLog(
            id_operateur=id_operateur,
            action=action,
            detail=detail,
            ip_address=(request.remote_addr if request else None),
            date_heure=datetime.now(),
        )
        db.session.add(row)
        db.session.commit()
    except Exception:
        db.session.rollback()


def ensure_incident_notification_table():
    """Crea la tabla de notificaciones si la aplicacion arranca sin migracion."""
    if getattr(ensure_incident_notification_table, '_done', False):
        return
    try:
        if not inspect(db.engine).has_table(IncidentNotification.__tablename__):
            IncidentNotification.__table__.create(db.engine)
        ensure_incident_notification_table._done = True
    except Exception:
        app.logger.exception('No se pudo verificar/crear la tabla incident_notification')


def ensure_incident_estado_historial_table():
    """Crea la tabla de historial de estados si la aplicacion arranca sin migracion."""
    if getattr(ensure_incident_estado_historial_table, '_done', False):
        return
    try:
        if not inspect(db.engine).has_table(IncidentEstadoHistorial.__tablename__):
            IncidentEstadoHistorial.__table__.create(db.engine)
        ensure_incident_estado_historial_table._done = True
    except Exception:
        app.logger.exception('No se pudo verificar/crear la tabla incident_estado_historial')


def ensure_apreciacion_dia_table():
    """Crea la tabla de apreciaciones diarias si la aplicacion arranca sin migracion."""
    if getattr(ensure_apreciacion_dia_table, '_done', False):
        return
    try:
        if not inspect(db.engine).has_table(ApreciacionDia.__tablename__):
            ApreciacionDia.__table__.create(db.engine)
        ensure_apreciacion_dia_table._done = True
    except Exception:
        app.logger.exception('No se pudo verificar/crear la tabla apreciacion_dia')


def ensure_apreciacion_dia_scope_columns():
    """Añade ciudad y agencia a la nota del día y sustituye la unicidad por fecha."""
    if getattr(ensure_apreciacion_dia_scope_columns, '_done', False):
        return
    try:
        from core.services.apreciacion_schema import sync_apreciacion_dia_scope

        if not inspect(db.engine).has_table(ApreciacionDia.__tablename__):
            ensure_apreciacion_dia_scope_columns._done = True
            return
        sync_apreciacion_dia_scope(db.engine)
        ensure_apreciacion_dia_scope_columns._done = True
    except Exception:
        db.session.rollback()
        app.logger.exception('No se pudo verificar el perímetro de apreciacion_dia')


def ensure_mensaje_info_table():
    """Crea la tabla del mensaje de cabecera si la aplicacion arranca sin migracion."""
    if getattr(ensure_mensaje_info_table, '_done', False):
        return
    try:
        if not inspect(db.engine).has_table(MensajeInfo.__tablename__):
            MensajeInfo.__table__.create(db.engine)
        ensure_mensaje_info_table._done = True
    except Exception:
        db.session.rollback()
        app.logger.exception('No se pudo verificar/crear la tabla mensaje_info')


def ensure_mensaje_info_tipo_column():
    """Añade el tipo del mensaje de cabecera (problema / informacion)."""
    if getattr(ensure_mensaje_info_tipo_column, '_done', False):
        return
    try:
        inspector = inspect(db.engine)
        if not inspector.has_table(MensajeInfo.__tablename__):
            ensure_mensaje_info_tipo_column._done = True
            return
        columns = {col['name'] for col in inspector.get_columns(MensajeInfo.__tablename__)}
        if 'tipo' not in columns:
            with db.engine.begin() as conn:
                conn.execute(text(
                    "ALTER TABLE mensaje_info ADD COLUMN tipo VARCHAR(20) NOT NULL DEFAULT 'problema'"
                ))
        ensure_mensaje_info_tipo_column._done = True
    except Exception:
        db.session.rollback()
        app.logger.exception('No se pudo verificar/crear la columna tipo en mensaje_info')


def ensure_client_categoria_column():
    """Añade client.categoria y reclasifica clientes corporativos si falta la columna."""
    if getattr(ensure_client_categoria_column, '_done', False):
        return
    try:
        inspector = inspect(db.engine)
        if not inspector.has_table('client'):
            ensure_client_categoria_column._done = True
            return

        columns = {col['name'] for col in inspector.get_columns('client')}
        if 'categoria' not in columns:
            with db.engine.begin() as conn:
                conn.execute(text(
                    "ALTER TABLE client ADD COLUMN categoria VARCHAR(20) NOT NULL DEFAULT 'particular'"
                ))
                try:
                    conn.execute(text('CREATE INDEX ix_client_categoria ON client (categoria)'))
                except Exception:
                    pass

            db.session.expire_all()
            for client in Client.query.all():
                if nom_indica_corporativo(client.nom):
                    client.categoria = 'corporativo'
            db.session.commit()

        ensure_client_categoria_column._done = True
    except Exception:
        db.session.rollback()
        app.logger.exception('No se pudo verificar/crear la columna client.categoria')


def ensure_operateur_categoria_column():
    """Añade operateur.categoria si falta la columna."""
    if getattr(ensure_operateur_categoria_column, '_done', False):
        return
    try:
        inspector = inspect(db.engine)
        if not inspector.has_table('operateur'):
            ensure_operateur_categoria_column._done = True
            return
        columns = {col['name'] for col in inspector.get_columns('operateur')}
        if 'categoria' not in columns:
            with db.engine.begin() as conn:
                conn.execute(text(
                    "ALTER TABLE operateur ADD COLUMN categoria VARCHAR(20) NOT NULL DEFAULT 'atencion_cliente'"
                ))
                try:
                    conn.execute(text('CREATE INDEX ix_operateur_categoria ON operateur (categoria)'))
                except Exception:
                    pass
        ensure_operateur_categoria_column._done = True
    except Exception:
        db.session.rollback()
        app.logger.exception('No se pudo verificar/crear la columna operateur.categoria')


def ensure_operateur_firma_column():
    """Añade operateur.firma_url si falta la columna."""
    if getattr(ensure_operateur_firma_column, '_done', False):
        return
    try:
        inspector = inspect(db.engine)
        if not inspector.has_table('operateur'):
            ensure_operateur_firma_column._done = True
            return
        columns = {col['name'] for col in inspector.get_columns('operateur')}
        if 'firma_url' not in columns:
            with db.engine.begin() as conn:
                conn.execute(text(
                    'ALTER TABLE operateur ADD COLUMN firma_url VARCHAR(255) NULL'
                ))
        ensure_operateur_firma_column._done = True
    except Exception:
        db.session.rollback()
        app.logger.exception('No se pudo verificar/crear la columna operateur.firma_url')


def ensure_materiales_tables():
    """Crea tablas de materiales si la aplicacion arranca sin migracion."""
    if getattr(ensure_materiales_tables, '_done', False):
        return
    try:
        for model in (Material, MaterialSalida, MaterialSalidaLinea):
            if not inspect(db.engine).has_table(model.__tablename__):
                model.__table__.create(db.engine)
        ensure_materiales_tables._done = True
    except Exception:
        app.logger.exception('No se pudo verificar/crear tablas de materiales')


def ensure_material_detail_columns():
    """Añade descripcion, modelo, foto y modificado_le si faltan en material."""
    if getattr(ensure_material_detail_columns, '_done', False):
        return
    try:
        inspector = inspect(db.engine)
        if not inspector.has_table('material'):
            ensure_material_detail_columns._done = True
            return
        columns = {col['name'] for col in inspector.get_columns('material')}
        alters = []
        if 'descripcion' not in columns:
            alters.append('ADD COLUMN descripcion TEXT NULL')
        if 'modelo' not in columns:
            alters.append('ADD COLUMN modelo VARCHAR(100) NULL')
        if 'foto' not in columns:
            alters.append('ADD COLUMN foto VARCHAR(255) NULL')
        if 'modificado_le' not in columns:
            alters.append('ADD COLUMN modificado_le DATETIME NULL')
        if alters:
            with db.engine.begin() as conn:
                for clause in alters:
                    conn.execute(text(f'ALTER TABLE material {clause}'))
        ensure_material_detail_columns._done = True
    except Exception:
        db.session.rollback()
        app.logger.exception('No se pudo verificar/crear columnas de detalle en material')


def ensure_material_fotos_storage():
    """Migre les photos de matériel vers un dossier persistant."""
    if getattr(ensure_material_fotos_storage, '_done', False):
        return
    try:
        from core.services.materiales_service import migrate_material_fotos_storage

        migrate_material_fotos_storage()
        ensure_material_fotos_storage._done = True
    except Exception:
        db.session.rollback()
        app.logger.exception('No se pudo migrar fotos de materiales')


def ensure_salida_observaciones_column():
    """Añade observaciones si falta en material_salida."""
    if getattr(ensure_salida_observaciones_column, '_done', False):
        return
    try:
        inspector = inspect(db.engine)
        if not inspector.has_table('material_salida'):
            ensure_salida_observaciones_column._done = True
            return
        columns = {col['name'] for col in inspector.get_columns('material_salida')}
        if 'observaciones' not in columns:
            with db.engine.begin() as conn:
                conn.execute(text('ALTER TABLE material_salida ADD COLUMN observaciones TEXT NULL'))
        ensure_salida_observaciones_column._done = True
    except Exception:
        db.session.rollback()
        app.logger.exception('No se pudo verificar/crear columna observaciones en material_salida')


def ensure_salida_tipo_column():
    """Añade tipo_salida si falta en material_salida (arranque sin migración)."""
    if getattr(ensure_salida_tipo_column, '_done', False):
        return
    try:
        inspector = inspect(db.engine)
        if not inspector.has_table('material_salida'):
            ensure_salida_tipo_column._done = True
            return
        columns = {col['name'] for col in inspector.get_columns('material_salida')}
        if 'tipo_salida' not in columns:
            with db.engine.begin() as conn:
                conn.execute(text(
                    "ALTER TABLE material_salida ADD COLUMN tipo_salida VARCHAR(20) NOT NULL DEFAULT 'uso_interno'"
                ))
                conn.execute(text("""
                    UPDATE material_salida
                    SET tipo_salida = 'incidencia'
                    WHERE id_client IS NOT NULL
                    AND EXISTS (
                        SELECT 1 FROM client c
                        WHERE c.id = material_salida.id_client
                        AND TRIM(COALESCE(c.nom, '')) != ''
                        AND LOWER(TRIM(c.nom)) != 'uso general'
                    )
                """))
                try:
                    conn.execute(text('CREATE INDEX ix_material_salida_tipo_salida ON material_salida (tipo_salida)'))
                except Exception:
                    pass
        ensure_salida_tipo_column._done = True
    except Exception:
        db.session.rollback()
        app.logger.exception('No se pudo verificar/crear columna tipo_salida en material_salida')


def ensure_incident_bitrix_cache_columns():
    """Añade columnas de cache Bitrix en incident si faltan (arranque sin migración)."""
    if getattr(ensure_incident_bitrix_cache_columns, '_done', False):
        return
    try:
        inspector = inspect(db.engine)
        if not inspector.has_table('incident'):
            ensure_incident_bitrix_cache_columns._done = True
            return
        columns = {col['name'] for col in inspector.get_columns('incident')}
        # Une colonne par ALTER : SQLite n'accepte pas plusieurs ADD COLUMN.
        # INTEGER au lieu de TINYINT(1) pour rester compatible SQLite / MariaDB.
        statements = []
        if 'bitrix_task_status' not in columns:
            statements.append('ALTER TABLE incident ADD COLUMN bitrix_task_status VARCHAR(2) NULL')
        if 'bitrix_status_label' not in columns:
            statements.append('ALTER TABLE incident ADD COLUMN bitrix_status_label VARCHAR(80) NULL')
        if 'bitrix_status_emoji' not in columns:
            statements.append('ALTER TABLE incident ADD COLUMN bitrix_status_emoji VARCHAR(10) NULL')
        if 'bitrix_responsible' not in columns:
            statements.append('ALTER TABLE incident ADD COLUMN bitrix_responsible VARCHAR(120) NULL')
        if 'bitrix_fetched_at' not in columns:
            statements.append('ALTER TABLE incident ADD COLUMN bitrix_fetched_at DATETIME NULL')
        if 'bitrix_fetch_locked' not in columns:
            statements.append('ALTER TABLE incident ADD COLUMN bitrix_fetch_locked INTEGER NOT NULL DEFAULT 0')
        if 'bitrix_deadline' not in columns:
            statements.append('ALTER TABLE incident ADD COLUMN bitrix_deadline DATETIME NULL')
        if 'bitrix_created_at' not in columns:
            statements.append('ALTER TABLE incident ADD COLUMN bitrix_created_at DATETIME NULL')
        if 'bitrix_closed_at' not in columns:
            statements.append('ALTER TABLE incident ADD COLUMN bitrix_closed_at DATETIME NULL')
        if 'bitrix_changed_at' not in columns:
            statements.append('ALTER TABLE incident ADD COLUMN bitrix_changed_at DATETIME NULL')
        if 'bitrix_priority' not in columns:
            statements.append('ALTER TABLE incident ADD COLUMN bitrix_priority VARCHAR(2) NULL')
        if 'bitrix_moved_at' not in columns:
            statements.append('ALTER TABLE incident ADD COLUMN bitrix_moved_at DATETIME NULL')
        if 'bitrix_last_error' not in columns:
            statements.append('ALTER TABLE incident ADD COLUMN bitrix_last_error VARCHAR(255) NULL')
        if statements:
            with db.engine.begin() as conn:
                for sql in statements:
                    conn.execute(text(sql))
        ensure_incident_bitrix_cache_columns._done = True
    except Exception:
        db.session.rollback()
        app.logger.exception('No se pudo verificar/crear columnas cache Bitrix en incident')


def ensure_incident_modificacion_columns():
    """Añade columnas de trazabilidad de modificación en incident si faltan."""
    if getattr(ensure_incident_modificacion_columns, '_done', False):
        return
    try:
        inspector = inspect(db.engine)
        if not inspector.has_table('incident'):
            ensure_incident_modificacion_columns._done = True
            return
        columns = {col['name'] for col in inspector.get_columns('incident')}
        statements = []
        if 'id_operateur_modificacion' not in columns:
            statements.append('ALTER TABLE incident ADD COLUMN id_operateur_modificacion INTEGER NULL')
        if 'modifie_le' not in columns:
            statements.append('ALTER TABLE incident ADD COLUMN modifie_le DATETIME NULL')
        if statements:
            with db.engine.begin() as conn:
                for sql in statements:
                    conn.execute(text(sql))
        ensure_incident_modificacion_columns._done = True
    except Exception:
        db.session.rollback()
        app.logger.exception('No se pudo verificar/crear columnas de modificación en incident')


def ensure_client_trazabilidad_columns():
    """Añade columnas de creador / modificador en client si faltan."""
    if getattr(ensure_client_trazabilidad_columns, '_done', False):
        return
    try:
        inspector = inspect(db.engine)
        if not inspector.has_table('client'):
            ensure_client_trazabilidad_columns._done = True
            return
        columns = {col['name'] for col in inspector.get_columns('client')}
        statements = []
        if 'id_operateur' not in columns:
            statements.append('ALTER TABLE client ADD COLUMN id_operateur INTEGER NULL')
        if 'id_operateur_modificacion' not in columns:
            statements.append('ALTER TABLE client ADD COLUMN id_operateur_modificacion INTEGER NULL')
        if 'modifie_le' not in columns:
            statements.append('ALTER TABLE client ADD COLUMN modifie_le DATETIME NULL')
        if statements:
            with db.engine.begin() as conn:
                for sql in statements:
                    conn.execute(text(sql))
        ensure_client_trazabilidad_columns._done = True
    except Exception:
        db.session.rollback()
        app.logger.exception('No se pudo verificar/crear columnas de trazabilidad en client')


def ensure_client_radius_cache_columns():
    """Añade columnas RADIUS en client si faltan (arranque sin migración)."""
    if getattr(ensure_client_radius_cache_columns, '_done', False):
        return
    try:
        inspector = inspect(db.engine)
        if not inspector.has_table('client'):
            ensure_client_radius_cache_columns._done = True
            return
        columns = {col['name'] for col in inspector.get_columns('client')}
        # Una columna por ALTER: más fiable en MariaDB / permisos parciales
        statements = []
        if 'username_radius' not in columns:
            statements.append('ALTER TABLE client ADD COLUMN username_radius VARCHAR(100) NULL')
        if 'radius_cache_json' not in columns:
            statements.append('ALTER TABLE client ADD COLUMN radius_cache_json TEXT NULL')
        if 'radius_cache_at' not in columns:
            statements.append('ALTER TABLE client ADD COLUMN radius_cache_at DATETIME NULL')
        if statements:
            with db.engine.begin() as conn:
                for sql in statements:
                    conn.execute(text(sql))
                    app.logger.info('RADIUS schema: %s', sql)
            # Index si la columna acaba de crearse
            if 'username_radius' not in columns:
                try:
                    with db.engine.begin() as conn:
                        conn.execute(text(
                            'CREATE INDEX ix_client_username_radius ON client (username_radius)'
                        ))
                except Exception:
                    db.session.rollback()
        ensure_client_radius_cache_columns._done = True
    except Exception:
        db.session.rollback()
        app.logger.exception('No se pudo verificar/crear columnas RADIUS en client')


def ensure_client_gps_columns():
    """Añade columnas GPS en client si faltan (arranque sin migración)."""
    if getattr(ensure_client_gps_columns, '_done', False):
        return
    try:
        inspector = inspect(db.engine)
        if not inspector.has_table('client'):
            ensure_client_gps_columns._done = True
            return
        columns = {col['name'] for col in inspector.get_columns('client')}
        statements = []
        if 'latitud' not in columns:
            statements.append('ALTER TABLE client ADD COLUMN latitud DECIMAL(10,7) NULL')
        if 'longitud' not in columns:
            statements.append('ALTER TABLE client ADD COLUMN longitud DECIMAL(10,7) NULL')
        if 'gps_actualizado_le' not in columns:
            statements.append('ALTER TABLE client ADD COLUMN gps_actualizado_le DATETIME NULL')
        if 'id_operateur_gps' not in columns:
            statements.append('ALTER TABLE client ADD COLUMN id_operateur_gps INTEGER NULL')
        if statements:
            with db.engine.begin() as conn:
                for sql in statements:
                    conn.execute(text(sql))
        ensure_client_gps_columns._done = True
    except Exception:
        db.session.rollback()
        app.logger.exception('No se pudo verificar/crear columnas GPS en client')


def ensure_instalacion_foto_table():
    """Crea la tabla instalacion_foto si falta (arranque sin migración)."""
    if getattr(ensure_instalacion_foto_table, '_done', False):
        return
    try:
        if not inspect(db.engine).has_table(InstalacionFoto.__tablename__):
            InstalacionFoto.__table__.create(db.engine)
        ensure_instalacion_foto_table._done = True
    except Exception:
        db.session.rollback()
        app.logger.exception('No se pudo verificar/crear la tabla instalacion_foto')


def ensure_instalacion_foto_id_client():
    """Añade id_client y deja id_salida nullable (arranque sin migración)."""
    if getattr(ensure_instalacion_foto_id_client, '_done', False):
        return
    try:
        inspector = inspect(db.engine)
        if not inspector.has_table('instalacion_foto'):
            ensure_instalacion_foto_id_client._done = True
            return
        columns = {col['name']: col for col in inspector.get_columns('instalacion_foto')}
        dialect = db.engine.dialect.name
        fks = inspector.get_foreign_keys('instalacion_foto')
        with db.engine.begin() as conn:
            if 'id_client' not in columns:
                conn.execute(text('ALTER TABLE instalacion_foto ADD COLUMN id_client INTEGER NULL'))
                try:
                    conn.execute(text(
                        'CREATE INDEX ix_instalacion_foto_id_client ON instalacion_foto (id_client)'
                    ))
                except Exception:
                    pass
            if inspector.has_table('material_salida'):
                conn.execute(text(
                    'UPDATE instalacion_foto SET id_client = ('
                    'SELECT material_salida.id_client FROM material_salida '
                    'WHERE material_salida.id = instalacion_foto.id_salida'
                    ') WHERE id_client IS NULL AND id_salida IS NOT NULL'
                ))
            col = columns.get('id_salida')
            if col is not None and not col.get('nullable', True) and dialect != 'sqlite':
                conn.execute(text(
                    'ALTER TABLE instalacion_foto MODIFY COLUMN id_salida INTEGER NULL'
                ))
            if dialect != 'sqlite':
                has_client_fk = any(
                    list(fk.get('constrained_columns') or []) == ['id_client'] for fk in fks
                )
                if not has_client_fk and inspector.has_table('client'):
                    try:
                        conn.execute(text(
                            'ALTER TABLE instalacion_foto ADD CONSTRAINT fk_instalacion_foto_id_client '
                            'FOREIGN KEY (id_client) REFERENCES client(id) ON DELETE CASCADE'
                        ))
                    except Exception:
                        pass
                for fk in fks:
                    if list(fk.get('constrained_columns') or []) != ['id_salida']:
                        continue
                    ondelete = ((fk.get('options') or {}).get('ondelete') or '').upper()
                    name = fk.get('name')
                    if name and ondelete == 'CASCADE':
                        try:
                            conn.execute(text(
                                f'ALTER TABLE instalacion_foto DROP FOREIGN KEY {name}'
                            ))
                            conn.execute(text(
                                'ALTER TABLE instalacion_foto ADD CONSTRAINT fk_instalacion_foto_id_salida '
                                'FOREIGN KEY (id_salida) REFERENCES material_salida(id) ON DELETE SET NULL'
                            ))
                        except Exception:
                            pass
        ensure_instalacion_foto_id_client._done = True
    except Exception:
        db.session.rollback()
        app.logger.exception('No se pudo verificar/crear id_client en instalacion_foto')


def ensure_instalaciones_sitio_schema():
    """Tablas client_sitio / instalacion / traslado, columnas de enlace y reprise (arranque sin migración)."""
    if getattr(ensure_instalaciones_sitio_schema, '_done', False):
        return
    try:
        inspector = inspect(db.engine)
        if not all(inspector.has_table(t) for t in ('client', 'material_salida', 'instalacion_foto')):
            ensure_instalaciones_sitio_schema._done = True
            return
        for model in (ClientSitio, Instalacion, InstalacionTrasladoLinea):
            if not inspector.has_table(model.__tablename__):
                model.__table__.create(db.engine)

        dialect = db.engine.dialect.name
        salida_cols = {col['name'] for col in inspector.get_columns('material_salida')}
        foto_cols = {col['name'] for col in inspector.get_columns('instalacion_foto')}
        with db.engine.begin() as conn:
            if 'id_instalacion' not in salida_cols:
                conn.execute(text('ALTER TABLE material_salida ADD COLUMN id_instalacion INTEGER NULL'))
                conn.execute(text(
                    'CREATE INDEX ix_material_salida_id_instalacion ON material_salida (id_instalacion)'
                ))
                if dialect != 'sqlite':
                    conn.execute(text(
                        'ALTER TABLE material_salida ADD CONSTRAINT fk_material_salida_id_instalacion '
                        'FOREIGN KEY (id_instalacion) REFERENCES instalacion(id) ON DELETE SET NULL'
                    ))
            if 'id_sitio' not in foto_cols:
                conn.execute(text('ALTER TABLE instalacion_foto ADD COLUMN id_sitio INTEGER NULL'))
                conn.execute(text(
                    'CREATE INDEX ix_instalacion_foto_id_sitio ON instalacion_foto (id_sitio)'
                ))
                if dialect != 'sqlite':
                    conn.execute(text(
                        'ALTER TABLE instalacion_foto ADD CONSTRAINT fk_instalacion_foto_id_sitio '
                        'FOREIGN KEY (id_sitio) REFERENCES client_sitio(id) ON DELETE CASCADE'
                    ))

        from core.services.instalaciones_backfill import run_instalaciones_backfill

        with db.engine.begin() as conn:
            run_instalaciones_backfill(conn)
        ensure_instalaciones_sitio_schema._done = True
    except Exception:
        db.session.rollback()
        app.logger.exception('No se pudo verificar/crear el esquema de sitios e instalaciones')


def build_comment_notification_message(actor_name, client_name):
    return f"El usuario {actor_name} ha comentado su incidencia del cliente {client_name}."


def create_comment_notifications(incident, actor):
    """Crea una notificacion por destinatario afectado, excepto el autor del comentario."""
    ensure_incident_notification_table()

    recipient_ids = set()
    if incident.id_operateur and incident.id_operateur != actor.id:
        recipient_ids.add(incident.id_operateur)

    previous_commenter_ids = (
        db.session.query(IncidentComentario.id_operateur)
        .filter(
            IncidentComentario.id_incident == incident.id,
            IncidentComentario.id_operateur.isnot(None),
            IncidentComentario.id_operateur != actor.id,
        )
        .distinct()
        .all()
    )
    recipient_ids.update(row[0] for row in previous_commenter_ids if row[0])

    if not recipient_ids:
        return 0

    message = build_comment_notification_message(
        actor.nom,
        incident.client.nom if incident.client else gettext('cliente desconocido'),
    )
    now = datetime.now()
    for recipient_id in recipient_ids:
        db.session.add(IncidentNotification(
            id_incident=incident.id,
            id_destinataire=recipient_id,
            id_auteur=actor.id,
            message=message,
            cree_le=now,
        ))
    return len(recipient_ids)


def mark_incident_notifications_read(incident_id, user_id):
    ensure_incident_notification_table()
    now = datetime.now()
    return (
        IncidentNotification.query
        .filter_by(id_incident=incident_id, id_destinataire=user_id, lue=False)
        .update({'lue': True, 'lue_le': now}, synchronize_session=False)
    )


def _extract_ref_bitrix(observations):
    """Extrait la ref Bitrix (5 a 10 chiffres) des observations. Prend la derniere si plusieurs."""
    if not observations or not str(observations).strip():
        return None
    obs = str(observations).strip()
    if re.match(r'^(\d{5,10})$', obs):
        return obs
    matches = re.findall(r'\b(\d{5,10})\b', obs)
    return matches[-1] if matches else None


# Statuts Bitrix24 (tasks.task.get) - en español + emoji
BITRIX_STATUS_LABELS = {
    '2': ('En espera de ejecución', '⏰'),
    '3': ('En curso', '🔄'),
    '4': ('En espera de control', '👀'),
    '5': ('Terminada', '✅'),
    '6': ('Aplazada', '⏸️'),
}

# Statuts où le vencimiento, la prioridad et le retard ont un sens métier.
# '5' Terminada : tâche fermée. '6' Aplazada : ajournée volontairement, pas un retard.
BITRIX_OVERDUE_STATUSES = ('2', '3', '4')

# Prioridad Bitrix24 (tasks.task.get) - en español + emoji
BITRIX_PRIORITY_LABELS = {
    '0': ('Baja', '🔽'),
    '1': ('Media', '➖'),
    '2': ('Alta', '🔺'),
}

# Icônes Font Awesome (ficha) : même famille que la sidebar, pas d'emoji.
BITRIX_STATUS_ICONS = {
    '2': 'fa-hourglass-start',
    '3': 'fa-spinner',
    '4': 'fa-user-check',
    '5': 'fa-check-circle',
    '6': 'fa-pause-circle',
}
BITRIX_STATUS_ICON_DEFAULT = 'fa-tasks'
BITRIX_PRIORITY_ICONS = {
    '0': 'fa-angle-down',
    '1': 'fa-minus',
    '2': 'fa-angle-double-up',
}

BITRIX_ERROR_DNS = (
    'No se puede contactar con Bitrix24: el servidor no resuelve el nombre de dominio. '
    'Compruebe la conexión a Internet del servidor y la variable BITRIX24_API en .env.'
)
BITRIX_ERROR_NETWORK = (
    'No se puede contactar con Bitrix24 desde el servidor. '
    'Compruebe la conexión de red y la URL del webhook en BITRIX24_API.'
)
BITRIX_ERROR_TIMEOUT = 'Tiempo de espera agotado al contactar con Bitrix24. Inténtelo de nuevo.'
BITRIX_ERROR_DISABLED = (
    'Consulta de estado Bitrix desactivada en este servidor '
    '(sin acceso a Internet hacia Bitrix24). Use el enlace para abrir la tarea.'
)


def bitrix_api_enabled():
    """True si les appels API Bitrix24 sont autorisés (URL configurée et non désactivée)."""
    flag = os.environ.get('BITRIX24_ENABLED', '').strip().lower()
    if flag in ('0', 'false', 'no', 'off'):
        return False
    return bool(os.environ.get('BITRIX24_API', '').strip())


def fetch_bitrix_info_for_incident(incident, force=False):
    from core.services.bitrix_cache_service import fetch_and_cache_bitrix_info

    if not bitrix_api_enabled():
        return None
    if incident.status != 'Bitrix' or not incident.ref_bitrix or not str(incident.ref_bitrix).strip():
        return None
    api_url = os.environ.get('BITRIX24_API', '').strip()

    def _fetch(task_id):
        return _get_bitrix_task_info(api_url, task_id)

    info = fetch_and_cache_bitrix_info(incident, _fetch, force=force)
    if info:
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
    return info


def _format_bitrix_connection_error(exc):
    """Traduit les erreurs réseau/DNS urllib en message lisible pour l'utilisateur."""
    import socket
    from urllib.error import HTTPError, URLError

    if isinstance(exc, HTTPError):
        return None

    reason = getattr(exc, 'reason', exc) if isinstance(exc, URLError) else exc
    if isinstance(reason, socket.gaierror):
        return BITRIX_ERROR_DNS
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return BITRIX_ERROR_TIMEOUT
    if isinstance(reason, ConnectionRefusedError):
        return BITRIX_ERROR_NETWORK

    msg = str(exc).lower()
    if 'name resolution' in msg or 'getaddrinfo failed' in msg or 'errno -3' in msg or 'errno -2' in msg:
        return BITRIX_ERROR_DNS
    if 'timed out' in msg or 'timeout' in msg:
        return BITRIX_ERROR_TIMEOUT
    if 'connection refused' in msg or 'network is unreachable' in msg:
        return BITRIX_ERROR_NETWORK
    return None


def _get_bitrix_task_info(api_base_url, task_id):
    """
    Appelle l'API Bitrix24 tasks.task.get.
    Retourne dict avec status_label, responsible_name, title ou {'error': msg}.
    """
    from urllib.parse import urlparse

    from core.services.bitrix_cache_service import parse_bitrix_datetime

    api_base_url = (api_base_url or '').strip()
    parsed = urlparse(api_base_url)
    if not parsed.scheme or not parsed.netloc:
        return {
            'error': (
                'URL BITRIX24_API inválida en .env '
                '(ejemplo: https://su-dominio.bitrix24.es/rest/1/xxxxx/)'
            )
        }

    try:
        import urllib.request
        import json
        url = f"{api_base_url.rstrip('/')}/tasks.task.get"
        payload = {
            "taskId": int(task_id),
            "select": [
                "ID", "TITLE", "STATUS", "REAL_STATUS", "RESPONSIBLE_ID", "RESPONSIBLE",
                "DEADLINE", "CREATED_DATE", "CLOSED_DATE", "CHANGED_DATE", "PRIORITY",
            ]
        }
        data = json.dumps(payload).encode('utf-8')
        req = urllib.request.Request(
            url, data=data,
            headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
            method='POST'
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            result = json.loads(resp.read().decode('utf-8'))
        if 'error' in result:
            return {'error': result.get('error_description', result.get('error', 'Error desconocido'))}
        task_data = result.get('result', {}).get('task', {})
        if not task_data:
            return {'error': 'Tarea no encontrada o acceso denegado'}
        status = str(task_data.get('status', task_data.get('realStatus', task_data.get('STATUS', ''))))
        status_data = BITRIX_STATUS_LABELS.get(status, (f'Estado {status}', '📋'))
        status_label = status_data[0] if isinstance(status_data, tuple) else status_data
        status_emoji = status_data[1] if isinstance(status_data, tuple) else '📋'
        responsible_id = task_data.get('responsibleId', task_data.get('RESPONSIBLE_ID', ''))
        responsible = task_data.get('responsible', {})
        responsible_name = responsible.get('name', '') if isinstance(responsible, dict) else str(responsible)
        if not responsible_name and responsible_id:
            responsible_name = f"ID: {responsible_id}"
        priority = str(task_data.get('priority', task_data.get('PRIORITY', '')) or '')
        return {
            'task_status': status,
            'status_label': status_label,
            'status_emoji': status_emoji,
            'responsible_name': responsible_name or '(no definido)',
            'title': task_data.get('title', task_data.get('TITLE', '')),
            'priority': priority,
            'deadline': parse_bitrix_datetime(task_data.get('deadline', task_data.get('DEADLINE'))),
            'created_date': parse_bitrix_datetime(
                task_data.get('createdDate', task_data.get('CREATED_DATE'))
            ),
            'closed_date': parse_bitrix_datetime(
                task_data.get('closedDate', task_data.get('CLOSED_DATE'))
            ),
            'changed_date': parse_bitrix_datetime(
                task_data.get('changedDate', task_data.get('CHANGED_DATE'))
            ),
        }
    except Exception as e:
        friendly = _format_bitrix_connection_error(e)
        if friendly:
            logging.warning('Bitrix24 API: %s', e)
            return {'error': friendly}

        err_msg = str(e)
        # Capturer le corps de la réponse pour les erreurs HTTP (ex: 401)
        try:
            from urllib.error import HTTPError
            if isinstance(e, HTTPError):
                body = e.read().decode('utf-8', errors='ignore')
                data = json.loads(body) if body else {}
                if 'error_description' in data:
                    err_msg = data['error_description']
                elif 'error' in data:
                    err_msg = data.get('error_description', data.get('error', body[:200]))
                if e.code == 401:
                    err_msg += " — Verifique le webhook Bitrix24: Applications > Developer resources > Incoming webhook. Cochez la permission 'tasks'."
        except Exception:
            pass
        return {'error': err_msg}


class Etat(db.Model):
    """Modelo para almacenar los informes generados por IA"""
    __tablename__ = 'etat'
    
    # Clave primaria
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    
    # Información básica
    titre = db.Column(db.String(255), nullable=False, index=True)
    type_etat = db.Column(db.String(50), nullable=False, index=True)  # 'summary', 'analysis', 'trend', 'custom'
    
    # Período de análisis
    periode_debut = db.Column(db.Date, nullable=True, index=True)
    periode_fin = db.Column(db.Date, nullable=True, index=True)
    
    # Contenido IA y datos
    contenu_ia = db.Column(db.Text, nullable=True)  # Texto generado por IA (formato JSON string)
    graphiques_data = db.Column(db.Text, nullable=True)  # Datos para gráficos (JSON string)
    parametres = db.Column(db.Text, nullable=True)  # Parámetros de generación (JSON string)
    
    # Estado y gestión
    statut = db.Column(db.String(20), nullable=False, default='generated', index=True)  # 'generating', 'generated', 'error'
    utilisateur = db.Column(db.String(100), nullable=True)  # Usuario que generó el estado
    
    # Cache y rendimiento
    hash_cache = db.Column(db.String(64), nullable=True, index=True)  # Hash de los parámetros para cache
    
    # Marcas de tiempo
    date_creation = db.Column(db.DateTime, nullable=False, default=datetime.now, index=True)
    date_modification = db.Column(db.DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)
    
    def __repr__(self):
        return f'<Etat {self.titre}>'
    
    def to_dict(self):
        """Convertir el informe en diccionario para JSON"""
        return {
            'id': self.id,
            'titre': self.titre,
            'type_etat': self.type_etat,
            'periode_debut': self.periode_debut.isoformat() if self.periode_debut else None,
            'periode_fin': self.periode_fin.isoformat() if self.periode_fin else None,
            'statut': self.statut,
            'utilisateur': self.utilisateur,
            'date_creation': self.date_creation.isoformat(),
            'date_modification': self.date_modification.isoformat()
        }

# Importar las rutas de los informes IA
from core.routes import etats_routes
from core.routes import materiales_routes
from core.routes import instalaciones_routes
from core.routes import atencion_cliente_routes
from core.routes import apreciaciones_routes
from core.routes import mensaje_routes

# Configurar filtros personalizados para templates
from core.utils import setup_template_filters
setup_template_filters(app)


def _safe_redirect_target(target):
    if not target or not str(target).strip():
        return None
    ref = urlparse(request.host_url)
    test = urlparse(urljoin(request.host_url, target))
    if test.scheme not in ('http', 'https') or ref.netloc != test.netloc:
        return None
    return target


def _resolve_next_url(default=None):
    """URL de retour sûre (liste filtrée, fiche, etc.) depuis GET ou POST."""
    default = default or url_for('clients')
    target = request.form.get('next') if request.method == 'POST' else request.args.get('next')
    return _safe_redirect_target(target) or default


def ensure_ciudad_agencia_seed():
    """Données de référence ville → agence (point 10.1)."""
    if Ciudad.query.count() > 0:
        return
    db.session.add_all([
        Ciudad(nombre='Malabo'),
        Ciudad(nombre='Bata'),
        Ciudad(nombre='Mongomo'),
    ])
    db.session.commit()
    by_name = {c.nombre: c.id for c in Ciudad.query.all()}
    for nombre, cid in (
        ('Malabo II Cede', by_name['Malabo']),
        ('Afrimal', by_name['Malabo']),
        ('Buena Esperanza 1', by_name['Malabo']),
        ('Cocoteros', by_name['Bata']),
        ('Mongomo', by_name['Mongomo']),
    ):
        db.session.add(Agencia(nombre=nombre, id_ciudad=cid))
    db.session.commit()


def ensure_default_admin_operateur():
    """Crée un unique superadmin si la table est vide.

    En production, DEFAULT_ADMIN_PASSWORD est obligatoire, distinct de
    « admin », et d'au moins 12 caractères. En développement, le repli
    local reste « admin » uniquement si la variable est absente.
    """
    if Operateur.query.count() > 0:
        return
    ensure_ciudad_agencia_seed()
    malabo = Ciudad.query.filter_by(nombre='Malabo').first()
    ag_malabo = Agencia.query.filter_by(nombre='Malabo II Cede').first()
    if not malabo or not ag_malabo:
        logger.warning('Impossible de creer l\'operateur par defaut: ciudad/agencia manquantes')
        return
    username = (os.environ.get('DEFAULT_ADMIN_USER') or 'admin').strip() or 'admin'
    password = (os.environ.get('DEFAULT_ADMIN_PASSWORD') or '').strip()
    if config_name == 'production':
        if not password or password.lower() == 'admin' or len(password) < 12:
            raise RuntimeError(
                "DEFAULT_ADMIN_PASSWORD obligatorio en produccion "
                "(minimo 12 caracteres, distinto de 'admin')."
            )
    elif not password:
        password = 'admin'
    db.session.add(Operateur(
        nom=username,
        telephone=username,
        email=username,
        mot_de_passe_hash=generate_password_hash(password),
        id_ciudad=malabo.id,
        id_agencia=ag_malabo.id,
        role=ROLE_SUPERADMIN,
        actif=True,
        cree_le=datetime.now(),
    ))
    db.session.commit()
    logger.info('Operateur par defaut cree (identifiant=%s)', username)


def ensure_legacy_admins_promoted_to_superadmin():
    """Promeut une seule fois les role='admin' historiques vers superadmin.

    Le marqueur est une ligne d'audit. Les comptes admin créés ensuite restent admin.
    Ignoré sous TESTING pour ne pas réécrire les fixtures.
    """
    if getattr(ensure_legacy_admins_promoted_to_superadmin, '_done', False):
        return
    if app.config.get('TESTING'):
        ensure_legacy_admins_promoted_to_superadmin._done = True
        return
    try:
        inspector = inspect(db.engine)
        if not inspector.has_table('operateur') or not inspector.has_table(AuditLog.__tablename__):
            return
        marked = db.session.execute(
            text(
                "SELECT 1 FROM audit_log WHERE action = :action LIMIT 1"
            ),
            {'action': LEGACY_ADMIN_PROMOTION},
        ).first() is not None
        if not marked:
            db.session.execute(
                text("UPDATE operateur SET role = 'superadmin' WHERE role = 'admin'")
            )
            db.session.add(AuditLog(
                action=LEGACY_ADMIN_PROMOTION,
                detail='roles admin historiques',
                ip_address=request.remote_addr,
                date_heure=datetime.now(),
            ))
            db.session.commit()
        ensure_legacy_admins_promoted_to_superadmin._done = True
    except Exception:
        db.session.rollback()
        app.logger.exception('No se pudo promover los roles admin a superadmin')


@app.errorhandler(403)
def acceso_denegado(_e):
    return render_template('403.html'), 403


@app.before_request
def require_authentication():
    ensure_client_categoria_column()
    ensure_operateur_categoria_column()
    ensure_operateur_firma_column()
    ensure_materiales_tables()
    ensure_material_detail_columns()
    ensure_material_fotos_storage()
    ensure_salida_observaciones_column()
    ensure_salida_tipo_column()
    ensure_incident_bitrix_cache_columns()
    ensure_incident_modificacion_columns()
    ensure_client_radius_cache_columns()
    ensure_client_trazabilidad_columns()
    ensure_client_gps_columns()
    ensure_instalacion_foto_table()
    ensure_instalacion_foto_id_client()
    ensure_instalaciones_sitio_schema()
    ensure_incident_estado_historial_table()
    ensure_apreciacion_dia_table()
    ensure_apreciacion_dia_scope_columns()
    ensure_mensaje_info_table()
    ensure_mensaje_info_tipo_column()
    ensure_legacy_admins_promoted_to_superadmin()
    if not request.endpoint or request.endpoint == 'static':
        return
    if request.endpoint in ('login', 'set_language'):
        return
    if not current_user.is_authenticated:
        return redirect(url_for('login', next=request.url))
    now_ts = time.time()
    idle_timeout_seconds = int(app.config.get('SESSION_IDLE_TIMEOUT', timedelta(minutes=30)).total_seconds())
    absolute_timeout_seconds = int(app.config.get('PERMANENT_SESSION_LIFETIME', timedelta(hours=12)).total_seconds())
    session_started_at = session.get('session_started_at')
    last_activity_at = session.get('last_activity_at')
    if not session_started_at:
        session['session_started_at'] = now_ts
        session_started_at = now_ts
    if not last_activity_at:
        session['last_activity_at'] = now_ts
        last_activity_at = now_ts
    if now_ts - float(session_started_at) >= absolute_timeout_seconds:
        uid = current_user.id
        logout_user()
        write_audit('LOGOUT_ABSOLUTE_TIMEOUT', id_operateur=uid)
        session.pop('last_activity_at', None)
        session.pop('session_started_at', None)
        flash(gettext('Su sesión ha expirado (duración máxima alcanzada). Vuelva a iniciar sesión.'), 'error')
        return redirect(url_for('login'))
    if now_ts - float(last_activity_at) >= idle_timeout_seconds:
        uid = current_user.id
        logout_user()
        write_audit('LOGOUT_IDLE_TIMEOUT', id_operateur=uid)
        session.pop('last_activity_at', None)
        session.pop('session_started_at', None)
        flash(gettext('Ha sido desconectado tras 30 minutos de inactividad.'), 'error')
        return redirect(url_for('login'))
    session['last_activity_at'] = now_ts


def _find_operateur_for_login(ident_raw):
    """Connexion par email (insensible à la casse), téléphone ou nom unique."""
    ident = (ident_raw or '').strip()
    if not ident:
        return None
    user = Operateur.query.filter(func.lower(Operateur.email) == ident.lower()).first()
    if user:
        return user
    user = Operateur.query.filter(Operateur.telephone == ident).first()
    if user:
        return user
    nom_matches = Operateur.query.filter(func.lower(Operateur.nom) == ident.lower()).all()
    if len(nom_matches) == 1:
        return nom_matches[0]
    compact = re.sub(r'[\s\-]+', '', ident)
    if compact and compact != ident:
        for op in Operateur.query.all():
            if op.telephone and re.sub(r'[\s\-]+', '', op.telephone) == compact:
                return op
    return None


def _compte_actif_pour_login(user):
    """NULL ou True = actif (compat. lignes anciennes) ; seuls False / 0 désactivent."""
    if user.actif is None:
        return True
    return bool(user.actif)


@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        nxt = _safe_redirect_target(request.args.get('next'))
        return redirect(nxt or url_for('dashboard'))
    if request.method == 'POST':
        ident = (request.form.get('identifiant') or request.form.get('email') or '').strip()
        password = request.form.get('password') or ''
        if not ident or not password:
            flash(gettext('Introduzca correo o teléfono y contraseña.'), 'error')
        else:
            user = _find_operateur_for_login(ident)
            if not user:
                flash(gettext('Credenciales incorrectas o cuenta desactivada.'), 'error')
            elif not _compte_actif_pour_login(user):
                flash(gettext('Cuenta desactivada.'), 'error')
            elif not (user.mot_de_passe_hash or '').strip():
                flash(gettext('Su cuenta no tiene contraseña asignada; contacte al administrador.'), 'error')
            elif check_password_hash(user.mot_de_passe_hash, password):
                login_user(user, remember=bool(request.form.get('remember')))
                session.permanent = True
                now_ts = time.time()
                session['session_started_at'] = now_ts
                session['last_activity_at'] = now_ts
                user.modifie_le = datetime.now()
                db.session.commit()
                write_audit('LOGIN', id_operateur=user.id)
                nxt = _safe_redirect_target(request.form.get('next') or request.args.get('next'))
                return redirect(nxt or url_for('dashboard'))
            else:
                flash(gettext('Credenciales incorrectas.'), 'error')
    return render_template('login.html')


@app.route('/logout')
def logout():
    if current_user.is_authenticated:
        uid = current_user.id
        logout_user()
        write_audit('LOGOUT', id_operateur=uid)
    session.pop('last_activity_at', None)
    session.pop('session_started_at', None)
    return redirect(url_for('login'))


@app.route('/api/session/ping', methods=['POST'])
@login_required
def session_ping():
    session['last_activity_at'] = time.time()
    return jsonify({'success': True})


@app.route('/perfil', methods=['GET', 'POST'])
@login_required
def perfil():
    if request.method == 'POST':
        password = request.form.get('password') or ''
        password2 = request.form.get('password2') or ''
        if password or password2:
            if password != password2:
                flash(gettext('Las contraseñas no coinciden.'), 'error')
            elif len(password) < 6:
                flash(gettext('La contraseña debe tener al menos 6 caracteres.'), 'error')
            else:
                current_user.mot_de_passe_hash = generate_password_hash(password)
                current_user.modifie_le = datetime.now()
                db.session.commit()
                flash(gettext('Contraseña actualizada.'), 'success')
        return redirect(url_for('perfil'))
    return render_template('perfil.html')


@app.route('/api/agencias/<int:id_ciudad>')
def api_agencias_por_ciudad(id_ciudad):
    if current_user.is_authenticated and not sees_all_movements():
        if id_ciudad != current_user.id_ciudad:
            return jsonify([])
        agencias = Agencia.query.filter_by(id=current_user.id_agencia).order_by(Agencia.nombre).all()
    else:
        agencias = Agencia.query.filter_by(id_ciudad=id_ciudad).order_by(Agencia.nombre).all()
    return jsonify([{'id': a.id, 'nombre': a.nombre} for a in agencias])


@app.route('/usuarios')
@superadmin_required
def usuarios():
    search_query = (request.args.get('search') or '').strip()
    role_filter = (request.args.get('role') or '').strip()
    categoria_filter = (request.args.get('categoria') or '').strip()
    actif_filter = (request.args.get('actif') or '').strip()
    ciudad_filter = (request.args.get('ciudad') or '').strip()
    agencia_filter = (request.args.get('agencia') or '').strip()

    if role_filter not in ('',) + ROLES_OPERATEUR:
        role_filter = ''
    if categoria_filter and categoria_filter not in CATEGORIAS_OPERATEUR:
        categoria_filter = ''
    if actif_filter not in ('', '1', '0'):
        actif_filter = ''

    ciudad_id = None
    if ciudad_filter:
        try:
            ciudad_id = int(ciudad_filter)
            if not db.session.get(Ciudad, ciudad_id):
                ciudad_id = None
                ciudad_filter = ''
        except (TypeError, ValueError):
            ciudad_id = None
            ciudad_filter = ''

    agencia_id = None
    if agencia_filter:
        try:
            agencia_id = int(agencia_filter)
            ag = db.session.get(Agencia, agencia_id)
            if not ag:
                agencia_id = None
                agencia_filter = ''
            elif ciudad_id and ag.id_ciudad != ciudad_id:
                agencia_id = None
                agencia_filter = ''
        except (TypeError, ValueError):
            agencia_id = None
            agencia_filter = ''

    query = Operateur.query.options(
        joinedload(Operateur.ciudad),
        joinedload(Operateur.agencia),
    )
    if search_query:
        query = query.filter(
            db.or_(
                Operateur.nom.contains(search_query),
                Operateur.telephone.contains(search_query),
                Operateur.email.contains(search_query),
            )
        )
    if role_filter:
        query = query.filter(Operateur.role == role_filter)
    if categoria_filter:
        query = query.filter(Operateur.categoria == categoria_filter)
    if actif_filter == '1':
        query = query.filter(Operateur.actif.is_(True))
    elif actif_filter == '0':
        query = query.filter(Operateur.actif.is_(False))
    if ciudad_id:
        query = query.filter(Operateur.id_ciudad == ciudad_id)
    if agencia_id:
        query = query.filter(Operateur.id_agencia == agencia_id)

    users = query.order_by(Operateur.nom).all()
    ciudades = Ciudad.query.order_by(Ciudad.nombre).all()
    if ciudad_id:
        agencias = Agencia.query.filter_by(id_ciudad=ciudad_id).order_by(Agencia.nombre).all()
    else:
        agencias = Agencia.query.order_by(Agencia.nombre).all()

    filters_active = bool(
        search_query or role_filter or categoria_filter or actif_filter or ciudad_filter or agencia_filter
    )
    return render_template(
        'usuarios.html',
        users=users,
        ciudades=ciudades,
        agencias=agencias,
        search_query=search_query,
        role_filter=role_filter,
        categoria_filter=categoria_filter,
        actif_filter=actif_filter,
        ciudad_filter=ciudad_filter,
        agencia_filter=agencia_filter,
        filters_active=filters_active,
    )


@app.route('/usuarios/nuevo', methods=['GET', 'POST'])
@superadmin_required
def nuevo_usuario():
    ciudades = Ciudad.query.order_by(Ciudad.nombre).all()
    if request.method == 'POST':
        nom = (request.form.get('nom') or '').strip()
        telephone = (request.form.get('telephone') or '').strip()
        email = (request.form.get('email') or '').strip() or None
        password = request.form.get('password') or ''
        id_ciudad = request.form.get('id_ciudad', type=int)
        id_agencia = request.form.get('id_agencia', type=int)
        role = normalize_role((request.form.get('role') or ROLE_USUARIO).strip())
        categoria = normalize_categoria_operateur(request.form.get('categoria'))
        if not nom or not telephone or not id_ciudad or not id_agencia:
            flash(gettext('Nombre, teléfono, ciudad y agencia son obligatorios.'), 'error')
        elif not password:
            flash(gettext('La contraseña es obligatoria para un nuevo usuario.'), 'error')
        else:
            ag = Agencia.query.get_or_404(id_agencia)
            if ag.id_ciudad != id_ciudad:
                flash(gettext('La agencia no pertenece a la ciudad seleccionada.'), 'error')
            elif email and Operateur.query.filter_by(email=email).first():
                flash(gettext('Ya existe un usuario con este correo.'), 'error')
            elif Operateur.query.filter_by(telephone=telephone).first():
                flash(gettext('Ya existe un usuario con este teléfono.'), 'error')
            else:
                u = Operateur(
                    nom=nom,
                    telephone=telephone,
                    email=email,
                    mot_de_passe_hash=generate_password_hash(password),
                    id_ciudad=id_ciudad,
                    id_agencia=id_agencia,
                    role=role,
                    categoria=categoria,
                    actif=True,
                    cree_le=datetime.now(),
                )
                db.session.add(u)
                db.session.commit()
                write_audit('CREATE_USER', id_operateur=current_user.id, detail=f'id={u.id}')
                flash(gettext('Usuario creado.'), 'success')
                return redirect(url_for('usuarios'))
    agencias = Agencia.query.order_by(Agencia.nombre).all() if request.method == 'GET' else []
    return render_template('nuevo_usuario.html', ciudades=ciudades, agencias=agencias)


@app.route('/usuarios/<int:user_id>/editar', methods=['GET', 'POST'])
@superadmin_required
def editar_usuario(user_id):
    u = Operateur.query.get_or_404(user_id)
    ciudades = Ciudad.query.order_by(Ciudad.nombre).all()
    if request.method == 'POST':
        nom = (request.form.get('nom') or '').strip()
        telephone = (request.form.get('telephone') or '').strip()
        email = (request.form.get('email') or '').strip() or None
        password = request.form.get('password') or ''
        id_ciudad = request.form.get('id_ciudad', type=int)
        id_agencia = request.form.get('id_agencia', type=int)
        role = normalize_role((request.form.get('role') or ROLE_USUARIO).strip())
        categoria = normalize_categoria_operateur(request.form.get('categoria'))
        if not nom or not telephone or not id_ciudad or not id_agencia:
            flash(gettext('Nombre, teléfono, ciudad y agencia son obligatorios.'), 'error')
        else:
            ag = Agencia.query.get_or_404(id_agencia)
            if ag.id_ciudad != id_ciudad:
                flash(gettext('La agencia no pertenece a la ciudad seleccionada.'), 'error')
            else:
                other = Operateur.query.filter(Operateur.email == email, Operateur.id != u.id).first() if email else None
                if other:
                    flash(gettext('Ya existe un usuario con este correo.'), 'error')
                else:
                    other_tel = Operateur.query.filter(Operateur.telephone == telephone, Operateur.id != u.id).first()
                    if other_tel:
                        flash(gettext('Ya existe un usuario con este teléfono.'), 'error')
                    else:
                        u.nom = nom
                        u.telephone = telephone
                        u.email = email
                        u.id_ciudad = id_ciudad
                        u.id_agencia = id_agencia
                        u.role = role
                        u.categoria = normalize_categoria_operateur(
                            request.form.get('categoria'), default=u.categoria
                        )
                        u.modifie_le = datetime.now()
                        if password.strip():
                            u.mot_de_passe_hash = generate_password_hash(password)
                        db.session.commit()
                        write_audit('UPDATE_USER', id_operateur=current_user.id, detail=f'id={u.id}')
                        flash(gettext('Usuario actualizado.'), 'success')
                        return redirect(url_for('usuarios'))
    agencias = Agencia.query.filter_by(id_ciudad=u.id_ciudad).order_by(Agencia.nombre).all()
    return render_template('editar_usuario.html', user=u, ciudades=ciudades, agencias=agencias)


@app.route('/usuarios/<int:user_id>/desactivar', methods=['POST'])
@superadmin_required
def desactivar_usuario(user_id):
    u = Operateur.query.get_or_404(user_id)
    if u.id == current_user.id:
        flash(gettext('No puede desactivar su propia cuenta.'), 'error')
        return redirect(url_for('usuarios'))
    u.actif = not u.actif
    u.modifie_le = datetime.now()
    db.session.commit()
    write_audit('TOGGLE_USER_ACTIVE', id_operateur=current_user.id, detail=f'id={user_id} actif={u.actif}')
    flash(gettext('Estado del usuario actualizado.'), 'success')
    return redirect(url_for('usuarios'))


def _allowed_avatar(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ('jpg', 'jpeg', 'png', 'webp')


@app.route('/usuarios/<int:user_id>/avatar', methods=['POST'])
@login_required
def upload_avatar_usuario(user_id):
    if not current_user.is_superadmin() and current_user.id != user_id:
        abort(403)
    u = Operateur.query.get_or_404(user_id)
    f = request.files.get('avatar')
    if not f or not f.filename:
        flash(gettext('Seleccione un archivo.'), 'error')
        return redirect(url_for('editar_usuario', user_id=user_id) if current_user.is_superadmin() else url_for('perfil'))
    if not _allowed_avatar(f.filename):
        flash(gettext('Formato no válido (JPG, PNG, WEBP).'), 'error')
        return redirect(url_for('editar_usuario', user_id=user_id) if current_user.is_superadmin() else url_for('perfil'))
    data = f.read()
    if len(data) > 2 * 1024 * 1024:
        flash(gettext('Archivo demasiado grande (máx. 2 MB).'), 'error')
        return redirect(url_for('editar_usuario', user_id=user_id) if current_user.is_superadmin() else url_for('perfil'))
    ext = secure_filename(f.filename).rsplit('.', 1)[-1].lower()
    av_dir = os.path.join(app.static_folder, 'avatars')
    os.makedirs(av_dir, exist_ok=True)
    fname = f'avatar_{user_id}.{ext}'
    path = os.path.join(av_dir, fname)
    with open(path, 'wb') as out:
        out.write(data)
    u.avatar_url = f'/static/avatars/{fname}'
    u.modifie_le = datetime.now()
    db.session.commit()
    flash(gettext('Avatar actualizado.'), 'success')
    if current_user.is_superadmin():
        return redirect(url_for('editar_usuario', user_id=user_id))
    return redirect(url_for('dashboard'))


MAX_FIRMA_BYTES = 2 * 1024 * 1024
_PNG_MAGIC = b'\x89PNG\r\n\x1a\n'
_FIRMA_FILENAME_RE = re.compile(r'^firma_(\d+)\.png$')


def _firma_upload_dir():
    upload_dir = os.path.join(os.path.dirname(app.static_folder), 'uploads', 'firmas')
    os.makedirs(upload_dir, exist_ok=True)
    return upload_dir


def _firma_filename(user_id):
    return f'firma_{int(user_id)}.png'


def _firma_file_path(user_id):
    return os.path.join(_firma_upload_dir(), _firma_filename(user_id))


def _firma_redirect(user_id):
    if current_user.is_superadmin():
        return redirect(url_for('editar_usuario', user_id=user_id))
    return redirect(url_for('perfil'))


def _user_can_manage_firma(user_id):
    return current_user.is_superadmin() or current_user.id == user_id


def _user_can_view_firma(user_id):
    return current_user.is_admin() or current_user.id == user_id


def _is_png_bytes(data):
    return bool(data) and data.startswith(_PNG_MAGIC)


@app.route('/uploads/firmas/<path:filename>')
@login_required
def serve_firma_usuario(filename):
    match = _FIRMA_FILENAME_RE.match(filename or '')
    if not match:
        abort(404)
    user_id = int(match.group(1))
    if not _user_can_view_firma(user_id):
        abort(403)
    path = os.path.join(_firma_upload_dir(), filename)
    if not os.path.isfile(path):
        abort(404)
    return send_file(path, mimetype='image/png')


@app.route('/usuarios/<int:user_id>/firma', methods=['POST'])
@login_required
def upload_firma_usuario(user_id):
    if not _user_can_manage_firma(user_id):
        abort(403)
    u = db.session.get(Operateur, user_id)
    if u is None:
        abort(404)
    f = request.files.get('firma')
    if not f or not f.filename:
        flash(gettext('Seleccione un archivo PNG.'), 'error')
        return _firma_redirect(user_id)
    ext = f.filename.rsplit('.', 1)[-1].lower() if '.' in f.filename else ''
    if ext != 'png':
        flash(gettext('Formato no válido. Use un PNG con fondo transparente.'), 'error')
        return _firma_redirect(user_id)
    data = f.read()
    if len(data) > MAX_FIRMA_BYTES:
        flash(gettext('Archivo demasiado grande (máx. 2 MB).'), 'error')
        return _firma_redirect(user_id)
    if not _is_png_bytes(data):
        flash(gettext('Formato no válido. Use un PNG con fondo transparente.'), 'error')
        return _firma_redirect(user_id)
    path = _firma_file_path(user_id)
    with open(path, 'wb') as out:
        out.write(data)
    u.firma_url = f'/uploads/firmas/{_firma_filename(user_id)}'
    u.modifie_le = datetime.now()
    db.session.commit()
    write_audit('UPDATE_USER_FIRMA', id_operateur=current_user.id, detail=f'id={u.id}')
    flash(gettext('Firma actualizada.'), 'success')
    return _firma_redirect(user_id)


@app.route('/usuarios/<int:user_id>/firma/eliminar', methods=['POST'])
@login_required
def eliminar_firma_usuario(user_id):
    if not _user_can_manage_firma(user_id):
        abort(403)
    u = db.session.get(Operateur, user_id)
    if u is None:
        abort(404)
    path = _firma_file_path(user_id)
    if os.path.isfile(path):
        try:
            os.remove(path)
        except OSError:
            app.logger.exception('No se pudo eliminar el archivo de firma')
    u.firma_url = None
    u.modifie_le = datetime.now()
    db.session.commit()
    write_audit('DELETE_USER_FIRMA', id_operateur=current_user.id, detail=f'id={u.id}')
    flash(gettext('Firma eliminada.'), 'success')
    return _firma_redirect(user_id)


@app.route('/audit-log')
@superadmin_required
def audit_log():
    user_id = request.args.get('user_id', type=int)
    date_from = request.args.get('date_from', '')
    date_to = request.args.get('date_to', '')
    page = request.args.get('page', 1, type=int)

    # Par défaut: 30 derniers jours
    if not date_from and not date_to:
        date_from_obj = datetime.now() - timedelta(days=30)
        date_to_obj = datetime.now()
        date_from = date_from_obj.strftime('%Y-%m-%d')
        date_to = date_to_obj.strftime('%Y-%m-%d')
    else:
        date_from_obj = None
        date_to_obj = None
        if date_from:
            try:
                date_from_obj = datetime.strptime(date_from, '%Y-%m-%d')
            except ValueError:
                flash(gettext('Formato inválido para fecha inicio.'), 'error')
                date_from = ''
        if date_to:
            try:
                date_to_obj = datetime.strptime(date_to, '%Y-%m-%d').replace(hour=23, minute=59, second=59)
            except ValueError:
                flash(gettext('Formato inválido para fecha fin.'), 'error')
                date_to = ''

    query = AuditLog.query
    if user_id:
        query = query.filter(AuditLog.id_operateur == user_id)
    if date_from_obj:
        query = query.filter(AuditLog.date_heure >= date_from_obj)
    if date_to_obj:
        query = query.filter(AuditLog.date_heure <= date_to_obj)

    logs_paginated = query.order_by(AuditLog.date_heure.desc()).paginate(
        page=page,
        per_page=50,
        error_out=False,
    )
    users = Operateur.query.order_by(Operateur.nom).all()
    return render_template(
        'audit_log.html',
        logs=logs_paginated,
        users=users,
        selected_user_id=user_id,
        date_from=date_from,
        date_to=date_to,
    )


@app.route('/audit-log/export.txt')
@superadmin_required
def audit_log_export_txt():
    user_id = request.args.get('user_id', type=int)
    date_from = request.args.get('date_from', '')
    date_to = request.args.get('date_to', '')

    date_from_obj = None
    date_to_obj = None
    if date_from:
        try:
            date_from_obj = datetime.strptime(date_from, '%Y-%m-%d')
        except ValueError:
            date_from = ''
    if date_to:
        try:
            date_to_obj = datetime.strptime(date_to, '%Y-%m-%d').replace(hour=23, minute=59, second=59)
        except ValueError:
            date_to = ''

    query = AuditLog.query
    if user_id:
        query = query.filter(AuditLog.id_operateur == user_id)
    if date_from_obj:
        query = query.filter(AuditLog.date_heure >= date_from_obj)
    if date_to_obj:
        query = query.filter(AuditLog.date_heure <= date_to_obj)

    rows = query.order_by(AuditLog.date_heure.desc()).all()
    lines = [
        'TRAZABILIDAD FCC_001',
        f'Generado: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}',
        f'Filtros: user_id={user_id or "ALL"} | desde={date_from or "N/A"} | hasta={date_to or "N/A"}',
        '-' * 100,
    ]
    for row in rows:
        user_name = row.operateur.nom if row.operateur else 'N/A'
        lines.append(
            f'{row.date_heure.strftime("%Y-%m-%d %H:%M:%S")} | {user_name} | {row.action} | '
            f'IP={row.ip_address or "-"} | {row.detail or ""}'
        )

    payload = '\n'.join(lines) + '\n'
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    response = make_response(payload)
    response.headers['Content-Type'] = 'text/plain; charset=utf-8'
    response.headers['Content-Disposition'] = f'attachment; filename="audit_log_{timestamp}.txt"'
    return response


# Route pour changer de langue
@app.route('/set_language/<language>')
def set_language(language=None):
    if language in app.config['LANGUAGES']:
        session['language'] = language
    dest = _safe_redirect_target(request.referrer) or url_for('dashboard')
    return redirect(dest)

# Routes principales
def _dashboard_scope_from_request():
    """Ciudad et agencia du dashboard. Hors superadmin, hors périmètre = ignoré."""
    from core.services.incidents_list_service import normalize_ciudad_agencia_filters

    return normalize_ciudad_agencia_filters(
        current_user,
        request.args.get('ciudad', '', type=str),
        request.args.get('agencia', '', type=str),
    )


def _apply_dashboard_incident_scope(query, ciudad_id, agencia_id):
    if ciudad_id:
        query = query.filter(Incident.client.has(id_ciudad=ciudad_id))
    if agencia_id:
        query = query.filter(Incident.operateur.has(id_agencia=agencia_id))
    return query


def _dashboard_period_query(query, start_date, end_date, ciudad_id, agencia_id):
    if start_date:
        query = query.filter(Incident.date_heure >= start_date)
    if end_date:
        query = query.filter(Incident.date_heure <= end_date)
    return _apply_dashboard_incident_scope(query, ciudad_id, agencia_id)


def _dashboard_scope_template_context(ciudad_filter, agencia_filter, ciudad_id):
    if not sees_all_movements():
        return {
            'ciudad_filter': '',
            'agencia_filter': '',
            'ciudades': [],
            'agencias': [],
            'agencias_catalogo': [],
        }
    from core.services.incidents_list_service import get_incidents_filter_options

    _, ciudades, agencias = get_incidents_filter_options(current_user, ciudad_id=ciudad_id)
    catalogo = [
        {'id': agencia.id, 'nombre': agencia.nombre, 'id_ciudad': agencia.id_ciudad}
        for agencia in Agencia.query.order_by(Agencia.nombre).all()
    ]
    return {
        'ciudad_filter': ciudad_filter,
        'agencia_filter': agencia_filter,
        'ciudades': ciudades,
        'agencias': agencias,
        'agencias_catalogo': catalogo,
    }


def _instalaciones_dashboard(ciudad_id, agencia_id):
    from core.services.instalaciones_service import instalaciones_del_dia

    if sees_all_movements():
        return instalaciones_del_dia(
            agencia_id=agencia_id,
            ciudad_id=ciudad_id,
            all_agencies=not ciudad_id and not agencia_id,
        )
    return instalaciones_del_dia(
        agencia_id=current_user.id_agencia,
        ciudad_id=current_user.id_ciudad,
        all_agencies=False,
    )


def _dashboard_status_totals(query):
    """Compte les statuts en SQL, sans charger les incidencias de la période."""
    total, resolus, attente, bitrix = query.with_entities(
        func.count(Incident.id),
        func.coalesce(func.sum(case((Incident.status == 'Solucionadas', 1), else_=0)), 0),
        func.coalesce(func.sum(case((Incident.status == 'Pendiente', 1), else_=0)), 0),
        func.coalesce(func.sum(case((Incident.status == 'Bitrix', 1), else_=0)), 0),
    ).one()
    return int(total or 0), int(resolus or 0), int(attente or 0), int(bitrix or 0)


@app.route('/')
@login_required
def dashboard():
    # Obtenir la période depuis les paramètres URL ou utiliser la valeur par défaut
    period = request.args.get('period', 'current_week')
    start_date, end_date = get_date_range_for_period(period)
    ciudad_filter, agencia_filter, ciudad_id, agencia_id = _dashboard_scope_from_request()
    
    # Construire la requête selon la période
    query = _dashboard_period_query(
        apply_incident_visibility(Incident.query),
        start_date, end_date, ciudad_id, agencia_id,
    )
    
    total_incidents, incidents_resolus, incidents_attente, incidents_bitrix = (
        _dashboard_status_totals(query)
    )

    instalaciones_dia = _instalaciones_dashboard(ciudad_id, agencia_id)
    
    # Données pour les graphiques selon la période
    operateurs_query = _dashboard_period_query(
        apply_incident_visibility(db.session.query(
            Operateur.id, Operateur.nom, func.count(Incident.id)
        ).join(Incident, Incident.id_operateur == Operateur.id)),
        start_date, end_date, ciudad_id, agencia_id,
    )
    
    incidents_par_operateur_raw = operateurs_query.group_by(Operateur.id, Operateur.nom).all()
    
    # [nom, count, id] : le clic du graphique ouvre la liste filtrée sur cet opérateur
    incidents_par_operateur = [[nom, count, op_id] for op_id, nom, count in incidents_par_operateur_raw]
    
    # Obtenir les 5 clients avec le plus d'incidents dans la période
    clients_recurrents_query = _dashboard_period_query(
        apply_incident_visibility(db.session.query(
            Client.id,
            Client.nom,
            Client.adresse,
            Client.categoria,
            func.count(Incident.id).label('incidents'),
            func.max(Incident.intitule).label('intitule'),
            func.max(Incident.date_heure).label('date_heure')
        ).join(Incident)),
        start_date, end_date, ciudad_id, agencia_id,
    )
    
    clients_recurrents = clients_recurrents_query.group_by(
        Client.id, Client.nom, Client.adresse, Client.categoria
    ).order_by(
        func.count(Incident.id).desc()
    ).limit(5).all()
    
    return render_template(
        'dashboard.html',
        total_incidents=total_incidents,
        incidents_resolus=incidents_resolus,
        incidents_attente=incidents_attente,
        incidents_bitrix=incidents_bitrix,
        instalaciones_dia=instalaciones_dia,
        incidents_par_operateur=incidents_par_operateur,
        clients_recurrents=clients_recurrents,
        current_period=period,
        period_date_from=start_date.strftime('%Y-%m-%d') if start_date else '',
        period_date_to=end_date.strftime('%Y-%m-%d') if end_date else '',
        **_dashboard_scope_template_context(ciudad_filter, agencia_filter, ciudad_id),
    )

RECHERCHE_LIMIT = 20


@app.route('/recherche')
def recherche():
    query = (request.args.get('q') or '').strip()
    if not query:
        return redirect(url_for('dashboard'))

    clients = []
    incidents = []
    clients_limited = False
    incidents_limited = False
    if len(query) >= 2:
        clients_query = scoped_clients_query().filter(
            db.or_(
                Client.nom.contains(query),
                Client.telephone.contains(query),
                Client.adresse.contains(query),
                Client.ville.contains(query),
            )
        ).order_by(Client.nom)
        clients_limited = clients_query.count() > RECHERCHE_LIMIT
        clients = clients_query.limit(RECHERCHE_LIMIT).all()
        _attach_client_incident_counts(clients)

        incidents_query = apply_incident_visibility(Incident.query).filter(
            db.or_(
                Incident.intitule.contains(query),
                Incident.observations.contains(query),
                Incident.client.has(Client.nom.contains(query)),
            )
        ).options(
            joinedload(Incident.client),
            joinedload(Incident.operateur),
        ).order_by(Incident.date_heure.desc())
        incidents_limited = incidents_query.count() > RECHERCHE_LIMIT
        incidents = incidents_query.limit(RECHERCHE_LIMIT).all()

    return render_template(
        'recherche.html',
        clients=clients,
        incidents=incidents,
        query=query,
        clients_limited=clients_limited,
        incidents_limited=incidents_limited,
        recherche_limit=RECHERCHE_LIMIT,
    )

@app.route('/aide')
def aide():
    try:
        from sqlalchemy import text
        result = db.session.execute(text("SELECT VERSION()"))
        mariadb_version = result.fetchone()[0]
    except Exception as e:
        mariadb_version = "Version non disponible"
        logger.warning('Erreur lors de la recuperation de la version BDD: %s', e)
    return render_template('aide.html', mariadb_version=mariadb_version)

# Routes CRUD pour les clients
def _paginated_clients_from_request():
    """Lista paginada y metadatos de filtros (lista y export Excel)."""
    from core.services.materiales_service import clamp_list_per_page

    page = request.args.get('page', 1, type=int)
    per_page = clamp_list_per_page(request.args.get('per_page', type=int))
    sort_by = request.args.get('sort', 'id')
    sort_order = request.args.get('order', 'desc')

    search_query = request.args.get('search', '')
    ville_filter = request.args.get('ville', '')
    ciudad_filter = request.args.get('ciudad', '', type=str)
    categoria_filter = request.args.get('categoria', '', type=str)
    categoria_value = parse_categoria_filter(categoria_filter)
    if categoria_filter and not categoria_value:
        categoria_filter = ''
    ciudad_id = None
    if ciudad_filter:
        try:
            ciudad_id = int(ciudad_filter)
            if not db.session.get(Ciudad, ciudad_id):
                ciudad_filter = ''
                ciudad_id = None
        except (ValueError, TypeError):
            ciudad_filter = ''
            ciudad_id = None

    query = scoped_clients_query().options(joinedload(Client.ciudad_row))

    if search_query:
        query = query.filter(
            db.or_(
                Client.nom.contains(search_query),
                Client.telephone.contains(search_query),
                Client.adresse.contains(search_query),
                Client.ville.contains(search_query),
                Client.ip_router.contains(search_query),
                Client.ip_antea.contains(search_query)
            )
        )

    if ville_filter:
        query = query.filter(Client.ville.contains(ville_filter))

    if ciudad_id:
        query = query.filter(Client.id_ciudad == ciudad_id)

    if categoria_value:
        query = query.filter(Client.categoria == categoria_value)

    if sort_by == 'id':
        query = query.order_by(
            Client.id.asc() if sort_order == 'asc' else Client.id.desc()
        )
    elif sort_by == 'nombre':
        query = query.order_by(
            Client.nom.asc() if sort_order == 'asc' else Client.nom.desc()
        )
    elif sort_by == 'direccion':
        query = query.order_by(
            Client.adresse.asc() if sort_order == 'asc' else Client.adresse.desc()
        )
    elif sort_by == 'incidents':
        incident_count_sq = (
            db.session.query(
                Incident.id_client.label('id_client'),
                func.count(Incident.id).label('cnt'),
            )
            .group_by(Incident.id_client)
            .subquery()
        )
        count_col = func.coalesce(incident_count_sq.c.cnt, 0)
        query = query.outerjoin(
            incident_count_sq, incident_count_sq.c.id_client == Client.id
        ).order_by(count_col.asc() if sort_order == 'asc' else count_col.desc())

    clients_paginated = query.paginate(
        page=page,
        per_page=per_page,
        error_out=False
    )
    _attach_client_incident_counts(clients_paginated.items)

    ciudades = ciudades_for_current_user()

    return {
        'clients': clients_paginated,
        'search_query': search_query,
        'ville_filter': ville_filter,
        'ciudad_filter': ciudad_filter,
        'categoria_filter': categoria_filter,
        'categorias_cliente': CATEGORIAS_CLIENTE,
        'categoria_cliente_labels': CATEGORIA_CLIENTE_LABELS,
        'ciudades': ciudades,
        'per_page': per_page,
        'sort_by': sort_by,
        'sort_order': sort_order,
    }


def _attach_client_incident_counts(clients):
    """Un COUNT groupé pour la page, à la place de client.incidents|length."""
    ids = [client.id for client in clients]
    counts = {}
    if ids:
        rows = (
            db.session.query(Incident.id_client, func.count(Incident.id))
            .filter(Incident.id_client.in_(ids))
            .group_by(Incident.id_client)
            .all()
        )
        counts = {client_id: int(total or 0) for client_id, total in rows}
    for client in clients:
        client.incident_count = counts.get(client.id, 0)


@app.route('/clients')
def clients():
    return render_template('clients.html', **_paginated_clients_from_request())


@app.route('/api/clients/export.xlsx')
def api_clients_export_xlsx():
    """Exportar la página actual de clientes en Excel (.xlsx)."""
    from core.services.clients_export_service import (
        build_clients_export_filename,
        build_clients_list_workbook,
    )

    try:
        context = _paginated_clients_from_request()
        buffer = build_clients_list_workbook(context['clients'].items)
        filename = build_clients_export_filename()
        return send_file(
            buffer,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=filename,
        )
    except Exception as e:
        flash(f'Error al exportar los clientes: {str(e)}', 'error')
        return redirect(url_for('clients', **request.args))

@app.route('/clients/nouveau', methods=['GET', 'POST'])
def nouveau_client():
    ciudades = ciudades_for_current_user()
    default_ciudad_id = current_user.id_ciudad or (ciudades[0].id if ciudades else None)
    if request.method == 'POST':
        id_ciudad = request.form.get('id_ciudad', type=int) or default_ciudad_id
        if not id_ciudad:
            flash(gettext('La ciudad es obligatoria.'), 'error')
            return render_template(
                'nouveau_client.html',
                ciudades=ciudades,
                default_ciudad_id=default_ciudad_id,
                categorias_cliente=CATEGORIAS_CLIENTE,
                categoria_cliente_labels=CATEGORIA_CLIENTE_LABELS,
                categoria_default=CATEGORIA_CLIENTE_DEFAULT,
            )
        categoria = normalize_categoria_cliente(request.form.get('categoria'))
        client = Client(
            nom=request.form['nom'],
            telephone=request.form['telephone'],
            adresse=request.form['adresse'],
            ville=request.form['ville'],
            ip_router=request.form['ip_router'],
            ip_antea=request.form['ip_antea'],
            username_radius=(request.form.get('username_radius') or '').strip() or None,
            id_ciudad=id_ciudad,
            categoria=categoria,
            id_operateur=current_user.id,
        )
        db.session.add(client)
        db.session.commit()
        write_audit(
            'CREATE_CLIENT',
            id_operateur=current_user.id,
            detail=f'client_id={client.id},categoria={client.categoria}',
        )
        flash(gettext('Cliente creado con éxito!'), 'success')
        return redirect(url_for('clients'))
    return render_template(
        'nouveau_client.html',
        ciudades=ciudades,
        default_ciudad_id=default_ciudad_id,
        categorias_cliente=CATEGORIAS_CLIENTE,
        categoria_cliente_labels=CATEGORIA_CLIENTE_LABELS,
        categoria_default=CATEGORIA_CLIENTE_DEFAULT,
    )

@app.route('/clients/<int:id>/modifier', methods=['GET', 'POST'])
def modifier_client(id):
    client = Client.query.get_or_404(id)
    require_client_visible(client)
    next_url = _resolve_next_url()
    ciudades = ciudades_for_current_user()
    default_ciudad_id = client.id_ciudad or current_user.id_ciudad or (ciudades[0].id if ciudades else None)

    if request.method == 'POST':
        old_username_radius = (client.username_radius or '').strip()
        client.nom = request.form['nom']
        client.telephone = request.form['telephone']
        client.adresse = request.form['adresse']
        client.ville = request.form['ville']
        client.ip_router = request.form['ip_router']
        client.ip_antea = request.form['ip_antea']
        client.username_radius = (request.form.get('username_radius') or '').strip() or None
        client.id_ciudad = request.form.get('id_ciudad', type=int) or default_ciudad_id
        client.categoria = normalize_categoria_cliente(request.form.get('categoria'), default=client.categoria)
        if not client.id_ciudad:
            flash(gettext('La ciudad es obligatoria.'), 'error')
            return render_template(
                'modifier_client.html',
                client=client,
                next_url=next_url,
                ciudades=ciudades,
                default_ciudad_id=default_ciudad_id,
                categorias_cliente=CATEGORIAS_CLIENTE,
                categoria_cliente_labels=CATEGORIA_CLIENTE_LABELS,
            )
        # Si cambia el username RADIUS, invalidar cache
        if old_username_radius != (client.username_radius or '').strip():
            client.radius_cache_json = None
            client.radius_cache_at = None
        sitio = client.sitio_activo
        if sitio is not None:
            sitio.adresse = client.adresse
            sitio.ville = client.ville
        client.id_operateur_modificacion = current_user.id
        client.modifie_le = datetime.now()
        db.session.commit()
        write_audit(
            'UPDATE_CLIENT',
            id_operateur=current_user.id,
            detail=f'client_id={client.id},categoria={client.categoria}',
        )
        flash(gettext('Cliente modificado con éxito!'), 'success')
        return redirect(next_url)

    return render_template(
        'modifier_client.html',
        client=client,
        next_url=next_url,
        ciudades=ciudades,
        default_ciudad_id=default_ciudad_id,
        categorias_cliente=CATEGORIAS_CLIENTE,
        categoria_cliente_labels=CATEGORIA_CLIENTE_LABELS,
    )

@app.route('/clients/<int:id>/supprimer', methods=['POST'])
def supprimer_client(id):
    client = Client.query.get_or_404(id)
    require_client_visible(client)
    cid = client.id
    db.session.delete(client)
    db.session.commit()
    write_audit('DELETE_CLIENT', id_operateur=current_user.id, detail=f'client_id={cid}')
    flash(gettext('Cliente eliminado con éxito!'), 'success')
    return redirect(url_for('clients'))

# Nouvelle route pour la fiche client détaillée
@app.route('/clients/<int:id>/fiche')
def fiche_client(id):
    client = Client.query.get_or_404(id)
    require_client_visible(client)
    incidents = apply_incident_visibility(
        Incident.query.filter_by(id_client=id)
    ).order_by(Incident.date_heure.desc()).all()
    return_url = _resolve_next_url()
    from core.services.materiales_service import get_client_material_rows
    from core.services.radius_service import get_client_radius_info, radius_enabled
    from core.services.instalaciones_service import client_instalacion_fotos, instalaciones_du_client

    agencia_id = None if sees_all_movements() else current_user.id_agencia
    ciudad_id = None if sees_all_movements() else current_user.id_ciudad
    material_rows = get_client_material_rows(id, agencia_id, ciudad_id=ciudad_id)
    instalaciones_cliente = instalaciones_du_client(client)
    instalacion_fotos = client_instalacion_fotos(client)
    slots_left = max(0, MAX_INSTALACION_FOTOS - len(instalacion_fotos))

    radius_info = None
    radius_defer_probe = False
    if radius_enabled():
        try:
            force = request.args.get('radius_refresh', '').strip() in ('1', 'true', 'yes')
            radius_defer_probe = not force
            radius_info = get_client_radius_info(client, force=force, probe=bool(force))
            db.session.commit()
        except Exception:
            db.session.rollback()
            app.logger.exception('Error al consultar RADIUS para client_id=%s', id)
            radius_info = {
                'status': 'error',
                'message': 'RADIUS no disponible temporalmente.',
                'from_cache': False,
            }

    return render_template(
        'fiche_client.html',
        client=client,
        incidents=incidents,
        material_rows=material_rows,
        instalaciones_cliente=instalaciones_cliente,
        return_url=return_url,
        radius_info=radius_info,
        radius_enabled=radius_enabled(),
        radius_defer_probe=radius_defer_probe,
        instalacion_fotos=instalacion_fotos,
        max_fotos=MAX_INSTALACION_FOTOS,
        slots_left=slots_left,
    )


@app.route('/api/clients/<int:id>/radius')
def api_client_radius_info(id):
    """API AJAX: datos RADIUS del cliente (cache 5 min).

    Sin ping CPE por defecto. force=1 o probe=1 vuelven a consultar y hacen ping.
    """
    from core.services.radius_service import get_client_radius_info, radius_enabled

    client = Client.query.get_or_404(id)
    require_client_visible(client)
    if not radius_enabled():
        return jsonify({'ok': False, 'error': 'Integración RADIUS desactivada.'}), 200

    force = request.args.get('force', '').strip() in ('1', 'true', 'yes')
    probe = force or request.args.get('probe', '').strip().lower() in ('1', 'true', 'yes')
    try:
        info = get_client_radius_info(client, force=force, probe=probe)
        db.session.commit()
    except Exception:
        db.session.rollback()
        app.logger.exception('Error API RADIUS client_id=%s', id)
        return jsonify({'ok': False, 'error': 'RADIUS no disponible temporalmente.'}), 200

    return jsonify({
        'ok': info.get('status') == 'ok',
        'data': info,
        'cached': bool(info.get('from_cache')),
    }), 200

# Nouvelle route pour imprimer la fiche client en PDF
@app.route('/clients/<int:id>/imprimer')
def imprimer_fiche_client(id):
    client = Client.query.get_or_404(id)
    require_client_visible(client)
    incidents = apply_incident_visibility(
        Incident.query.filter_by(id_client=id)
    ).order_by(Incident.date_heure.desc()).all()
    
    # Pour l'instant, rediriger vers la version HTML pour éviter les problèmes WeasyPrint
    flash(gettext('Generación de PDF temporalmente desactivada. Utilice la impresión del navegador (Ctrl+P).'), 'info')
    return redirect(url_for('fiche_client_print', id=id))

# Route alternative pour l'impression via le navigateur
@app.route('/clients/<int:id>/imprimer-html')
def fiche_client_print(id):
    client = Client.query.get_or_404(id)
    require_client_visible(client)
    incidents = apply_incident_visibility(
        Incident.query.filter_by(id_client=id)
    ).order_by(Incident.date_heure.desc()).all()
    return render_template('fiche_client_pdf.html', client=client, incidents=incidents)

# Route pour vérifier la connectivité du client (ping)
@app.route('/clients/<int:id>/verificar')
def verificar_cliente(id):
    import subprocess
    import platform
    import re
    import shutil
    
    client = Client.query.get_or_404(id)
    require_client_visible(client)
    
    # Fonction pour effectuer un ping
    def ping_ip(ip_address, count=10):
        if not ip_address:
            return {
                'success': False,
                'ip': ip_address,
                'error': 'IP no configurada',
                'packets_sent': 0,
                'packets_received': 0,
                'packets_lost': 0,
                'packet_loss': 100,
                'min_time': 0,
                'avg_time': 0,
                'max_time': 0,
                'raw_output': ''
            }
        
        try:
            # Détecter le système d'exploitation
            param = '-n' if platform.system().lower() == 'windows' else '-c'
            
            # Localiser le binaire ping (souvent absent dans certaines images Docker minimales)
            ping_cmd = shutil.which('ping')
            if not ping_cmd:
                return {
                    'success': False,
                    'ip': ip_address,
                    'error': "Commande 'ping' introuvable dans le conteneur (installer iputils-ping).",
                    'packets_sent': count,
                    'packets_received': 0,
                    'packets_lost': count,
                    'packet_loss': 100,
                    'min_time': 0,
                    'avg_time': 0,
                    'max_time': 0,
                    'raw_output': ''
                }

            # Exécuter le ping
            command = [ping_cmd, param, str(count), ip_address]
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=30,
                encoding='utf-8',
                errors='ignore'
            )
            
            output = result.stdout
            
            # Parser les résultats selon le système
            if platform.system().lower() == 'windows':
                # Parser pour Windows
                packets_sent = count
                packets_received = 0
                packets_lost = 0
                packet_loss = 100
                min_time = 0
                avg_time = 0
                max_time = 0
                
                # Chercher les paquets reçus
                received_match = re.search(r'Recibidos = (\d+)', output)
                if not received_match:
                    received_match = re.search(r'Received = (\d+)', output)
                
                if received_match:
                    packets_received = int(received_match.group(1))
                    packets_lost = packets_sent - packets_received
                    packet_loss = (packets_lost / packets_sent) * 100
                
                # Chercher les temps min/max/avg
                time_match = re.search(r'M[ií]nimo = (\d+)ms.*M[áa]ximo = (\d+)ms.*Media = (\d+)ms', output)
                if not time_match:
                    time_match = re.search(r'Minimum = (\d+)ms.*Maximum = (\d+)ms.*Average = (\d+)ms', output)
                
                if time_match:
                    min_time = int(time_match.group(1))
                    max_time = int(time_match.group(2))
                    avg_time = int(time_match.group(3))
                
            else:
                # Parser pour Linux/Unix
                packets_sent = count
                packets_received = 0
                packets_lost = 0
                packet_loss = 100
                
                received_match = re.search(r'(\d+) received', output)
                if received_match:
                    packets_received = int(received_match.group(1))
                    packets_lost = packets_sent - packets_received
                    packet_loss = (packets_lost / packets_sent) * 100
                
                time_match = re.search(r'min/avg/max.*= ([\d.]+)/([\d.]+)/([\d.]+)', output)
                if time_match:
                    min_time = float(time_match.group(1))
                    avg_time = float(time_match.group(2))
                    max_time = float(time_match.group(3))
                else:
                    min_time = 0
                    avg_time = 0
                    max_time = 0
            
            return {
                'success': packets_received > 0,
                'ip': ip_address,
                'packets_sent': packets_sent,
                'packets_received': packets_received,
                'packets_lost': packets_lost,
                'packet_loss': round(packet_loss, 2),
                'min_time': min_time,
                'avg_time': avg_time,
                'max_time': max_time,
                'raw_output': output
            }
            
        except subprocess.TimeoutExpired:
            return {
                'success': False,
                'ip': ip_address,
                'error': 'Timeout - El ping tardó demasiado',
                'packets_sent': count,
                'packets_received': 0,
                'packets_lost': count,
                'packet_loss': 100,
                'min_time': 0,
                'avg_time': 0,
                'max_time': 0,
                'raw_output': ''
            }
        except Exception as e:
            return {
                'success': False,
                'ip': ip_address,
                'error': str(e),
                'packets_sent': count,
                'packets_received': 0,
                'packets_lost': count,
                'packet_loss': 100,
                'min_time': 0,
                'avg_time': 0,
                'max_time': 0,
                'raw_output': ''
            }
    
    # Effectuer les pings
    resultado_router = ping_ip(client.ip_router, 10)
    resultado_antena = ping_ip(client.ip_antea, 10)
    
    # Retourner JSON si requête AJAX (pour modal)
    if request.headers.get('Accept', '').find('application/json') != -1 or request.args.get('format') == 'json':
        return jsonify({
            'client': {
                'id': client.id,
                'nom': client.nom,
                'adresse': client.adresse or '',
                'ville': client.ville or ''
            },
            'resultado_router': resultado_router,
            'resultado_antena': resultado_antena
        })
    
    return render_template('result_check_client.html', 
                         client=client,
                         resultado_router=resultado_router,
                         resultado_antena=resultado_antena)

# Routes CRUD pour les opérateurs
@app.route('/operateurs')
@superadmin_required
def operateurs():
    operateurs = Operateur.query.all()
    return render_template('operateurs.html', operateurs=operateurs)

@app.route('/operateurs/nouveau', methods=['GET', 'POST'])
@superadmin_required
def nouveau_operateur():
    if request.method == 'POST':
        operateur = Operateur(
            nom=request.form['nom'],
            telephone=request.form['telephone']
        )
        db.session.add(operateur)
        db.session.commit()
        flash(gettext('Operador creado con éxito!'), 'success')
        return redirect(url_for('operateurs'))
    return render_template('nouveau_operateur.html')

@app.route('/operateurs/<int:id>/modifier', methods=['GET', 'POST'])
@superadmin_required
def modifier_operateur(id):
    operateur = Operateur.query.get_or_404(id)
    if request.method == 'POST':
        operateur.nom = request.form['nom']
        operateur.telephone = request.form['telephone']
        db.session.commit()
        flash(gettext('Operador modificado con éxito!'), 'success')
        return redirect(url_for('operateurs'))
    return render_template('modifier_operateur.html', operateur=operateur)

@app.route('/operateurs/<int:id>/supprimer', methods=['POST'])
@superadmin_required
def supprimer_operateur(id):
    operateur = Operateur.query.get_or_404(id)
    db.session.delete(operateur)
    db.session.commit()
    flash(gettext('Operador eliminado con éxito!'), 'success')
    return redirect(url_for('operateurs'))

# Routes CRUD pour les incidents
def _paginated_incidents_from_request():
    """Lista paginada y metadatos de filtros (lista y export Excel)."""
    from core.services.incidents_list_service import (
        apply_incidents_sort,
        build_filtered_incidents_query,
        get_bitrix_status_filter_choices,
        get_incidents_category_counts,
        get_incidents_filter_options,
        get_incidents_list_params,
    )

    from core.services.bitrix_cache_service import build_bitrix_list_context

    params = get_incidents_list_params(request)
    for message, category in params.get('flash_messages', []):
        flash(message, category)

    query, params = build_filtered_incidents_query(current_user, params)
    incidents_corporativo_count, incidents_particular_count = get_incidents_category_counts(query)
    query = apply_incidents_sort(query, params['sort_by'], params['sort_order'])
    incidents_paginated = query.paginate(
        page=params['page'],
        per_page=params['per_page'],
        error_out=False,
    )
    operateurs, ciudades, agencias = get_incidents_filter_options(
        current_user,
        ciudad_id=params.get('ciudad_id'),
    )
    return {
        'incidents': incidents_paginated,
        'status_filter': params['status_filter'],
        'bitrix_status_filter': params.get('bitrix_status_filter', ''),
        'bitrix_status_choices': get_bitrix_status_filter_choices(),
        'search_query': params['search_query'],
        'date_from': params['date_from'],
        'date_to': params['date_to'],
        'operateur_filter': params['operateur_filter'],
        'ciudad_filter': params['ciudad_filter'],
        'agencia_filter': params['agencia_filter'],
        'ciudades': ciudades,
        'agencias': agencias,
        'operateurs': operateurs,
        'per_page': params['per_page'],
        'sort_by': params['sort_by'],
        'sort_order': params['sort_order'],
        'incidents_corporativo_count': incidents_corporativo_count,
        'incidents_particular_count': incidents_particular_count,
        'bitrix_list_info': build_bitrix_list_context(incidents_paginated.items),
    }


@app.route('/incidents')
def incidents():
    return render_template('incidents.html', **_paginated_incidents_from_request())


@app.route('/api/incidents/export.xlsx')
def api_incidents_export_xlsx():
    """Exportar la página actual de incidencias en Excel (.xlsx)."""
    from core.services.incidents_export_service import (
        build_export_filename,
        build_incidents_list_workbook,
    )

    try:
        context = _paginated_incidents_from_request()
        buffer = build_incidents_list_workbook(context['incidents'].items)
        filename = build_export_filename()
        return send_file(
            buffer,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=filename,
        )
    except Exception as e:
        flash(f'Error al exportar las incidencias: {str(e)}', 'error')
        return redirect(url_for('incidents', **request.args))

@app.route('/incidents/nouveau', methods=['GET', 'POST'])
def nouveau_incident():
    if request.method == 'POST':
        client = db.session.get(Client, request.form.get('id_client', type=int))
        if not user_can_access_client(client):
            abort(403)
        if not client_in_movement_ciudad(client):
            flash(gettext('Solo puede registrar una incidencia de un cliente de su ciudad.'), 'error')
            return redirect(url_for('nouveau_incident'))
        incident = Incident(
            id_client=request.form['id_client'],
            intitule=request.form['intitule'],
            observations=request.form['observations'],
            status=request.form['status'],
            id_operateur=current_user.id,
        )
        if request.form.get('status') == 'Bitrix':
            ref = request.form.get('ref_bitrix', '').strip()[:10]
            if not ref:
                ref = _extract_ref_bitrix(request.form.get('observations'))
            incident.ref_bitrix = ref or None
        db.session.add(incident)
        db.session.flush()
        record_incident_estado_change(
            incident,
            estado_anterior=None,
            estado_nuevo=incident.status,
            id_operateur=current_user.id,
            ref_bitrix=incident.ref_bitrix,
            cambiado_en=incident.date_heure or datetime.now(),
        )
        db.session.commit()
        write_audit(
            'CREATE_INCIDENT',
            id_operateur=current_user.id,
            detail=f'incident_id={incident.id},status={incident.status}',
        )
        flash(gettext('Incidencia creada con éxito!'), 'success')
        return redirect(url_for('incidents'))

    clients_query = scoped_clients_query()
    if not sees_all_movements():
        clients_query = clients_query.filter(Client.id_ciudad == current_user.id_ciudad)
    clients_count = clients_query.count()
    preselected_client_id = request.args.get('client', type=int) or request.args.get('id_client', type=int)
    preselected_client = None
    if preselected_client_id:
        chosen = db.session.get(Client, preselected_client_id)
        if chosen and user_can_access_client(chosen) and client_in_movement_ciudad(chosen):
            preselected_client = _client_search_payload(chosen)
        else:
            preselected_client_id = None
    return render_template(
        'nouveau_incident.html',
        clients_count=clients_count,
        preselected_client=preselected_client,
        preselected_client_id=preselected_client_id,
    )

@app.route('/incidents/<int:id>/fiche_incident')
def fiche_incident(id):
    from core.services.bitrix_cache_service import build_bitrix_task_extras

    incident = Incident.query.get_or_404(id)
    if not user_can_access_incident(incident):
        abort(403)
    notifications_lues = mark_incident_notifications_read(incident.id, current_user.id)
    if notifications_lues:
        db.session.commit()
    comentarios = (
        IncidentComentario.query.filter_by(id_incident=incident.id)
        .order_by(IncidentComentario.creado_en.asc())
        .options(joinedload(IncidentComentario.operateur))
        .all()
    )
    abrir_comentario = request.args.get('abrir_comentario') == '1'
    can_modify_incident = user_can_modify_incident(incident)
    from core.services.bitrix_cache_service import (
        incident_bitrix_info_from_cache,
        should_fetch_bitrix_from_api,
    )

    bitrix_info = None
    bitrix_auto_load = False
    bitrix_task_extras = None
    if incident.status == 'Bitrix' and incident.ref_bitrix and bitrix_api_enabled():
        bitrix_info = incident_bitrix_info_from_cache(incident)
        bitrix_auto_load = should_fetch_bitrix_from_api(incident)
        if bitrix_info and 'error' not in bitrix_info:
            bitrix_task_extras = build_bitrix_task_extras(incident)
    return_url = _resolve_next_url(url_for('incidents'))
    return render_template(
        'fiche_incident.html',
        incident=incident,
        bitrix_info=bitrix_info,
        bitrix_auto_load=bitrix_auto_load,
        bitrix_task_extras=bitrix_task_extras,
        comentarios=comentarios,
        can_modify_incident=can_modify_incident,
        abrir_comentario=abrir_comentario,
        return_url=return_url,
    )


@app.route('/incidents/<int:id>/comentario', methods=['POST'])
def agregar_comentario_incident(id):
    incident = Incident.query.get_or_404(id)
    if not user_can_access_incident(incident):
        abort(403)
    contenido = (request.form.get('contenido') or '').strip()
    if not contenido:
        flash(gettext('El comentario no puede estar vacío.'), 'error')
        return redirect(url_for('fiche_incident', id=id, abrir_comentario='1'))
    if len(contenido) > 1000:
        flash(gettext('El comentario no puede superar 1000 caracteres.'), 'error')
        return redirect(url_for('fiche_incident', id=id, abrir_comentario='1'))
    row = IncidentComentario(
        id_incident=id,
        id_operateur=current_user.id,
        contenido=contenido,
    )
    db.session.add(row)
    create_comment_notifications(incident, current_user)
    db.session.commit()
    write_audit('COMMENT_INCIDENT', id_operateur=current_user.id, detail=f'incident_id={id}')
    flash(gettext('Comentario publicado.'), 'success')
    return redirect(url_for('fiche_incident', id=id))


@app.route('/api/incidents/<int:id>/bitrix-info')
def api_incident_bitrix_info(id):
    """API pour récupérer les infos Bitrix d'un incident (AJAX)."""
    from core.services.bitrix_cache_service import build_bitrix_task_extras

    incident = Incident.query.get_or_404(id)
    if not user_can_access_incident(incident):
        abort(403)
    if incident.status != 'Bitrix' or not incident.ref_bitrix or not str(incident.ref_bitrix).strip():
        return jsonify({'ok': False, 'error': 'Incident non Bitrix ou sans ref_bitrix'}), 400
    if not bitrix_api_enabled():
        return jsonify({'ok': False, 'error': BITRIX_ERROR_DISABLED}), 200

    force = request.args.get('force', '').strip() in ('1', 'true', 'yes')
    info = fetch_bitrix_info_for_incident(incident, force=force)
    if not info:
        return jsonify({'ok': False, 'error': 'BITRIX24_API non configurée'}), 500
    if 'error' in info:
        return jsonify({'ok': False, 'error': info['error']}), 200

    # Les datetime bruts ne sont pas sérialisés lisiblement par jsonify : on expose les labels.
    omitted = ('from_cache', 'task_status', 'deadline', 'created_date', 'closed_date', 'changed_date')
    payload = {k: v for k, v in info.items() if k not in omitted}
    extras = build_bitrix_task_extras(incident)
    if extras:
        payload.update({k: v for k, v in extras.items() if k != 'deadline'})
    return jsonify({
        'ok': True,
        'data': payload,
        'cached': bool(info.get('from_cache')),
    }), 200


@app.route('/incidents/<int:id>/modifier', methods=['GET', 'POST'])
def modifier_incident(id):
    incident = Incident.query.get_or_404(id)
    if not user_can_modify_incident(incident):
        abort(403)
    next_url = _resolve_next_url(url_for('incidents'))
    
    if request.method == 'POST':
        from core.services.bitrix_cache_service import clear_bitrix_cache

        old_status = incident.status
        old_ref = incident.ref_bitrix
        client = db.session.get(Client, request.form.get('id_client', type=int))
        if not user_can_access_client(client):
            abort(403)
        if not client_in_movement_ciudad(client):
            flash(gettext('Solo puede registrar una incidencia de un cliente de su ciudad.'), 'error')
            return redirect(url_for('modifier_incident', id=incident.id))
        incident.id_client = request.form['id_client']
        incident.intitule = request.form['intitule']
        incident.observations = request.form['observations']
        incident.status = request.form['status']
        incident.id_operateur_modificacion = current_user.id
        incident.modifie_le = datetime.now()
        if request.form.get('status') == 'Bitrix':
            ref = request.form.get('ref_bitrix', '').strip()[:10]
            if not ref:
                ref = _extract_ref_bitrix(request.form.get('observations'))
            incident.ref_bitrix = ref or None
        else:
            incident.ref_bitrix = None
        if incident.status != 'Bitrix' or incident.ref_bitrix != old_ref or old_status != incident.status:
            clear_bitrix_cache(incident)
        status_changed = old_status != incident.status
        if status_changed:
            record_incident_estado_change(
                incident,
                estado_anterior=old_status,
                estado_nuevo=incident.status,
                id_operateur=current_user.id,
                ref_bitrix=incident.ref_bitrix,
            )
        db.session.commit()
        audit_detail = f'incident_id={incident.id}'
        if status_changed:
            audit_detail = f'incident_id={incident.id},{old_status}→{incident.status}'
        write_audit('UPDATE_INCIDENT', id_operateur=current_user.id, detail=audit_detail)
        flash(gettext('Incidencia modificada con éxito!'), 'success')
        return redirect(next_url)

    ref_bitrix_display = incident.ref_bitrix or (_extract_ref_bitrix(incident.observations) if incident.status == 'Bitrix' else '')
    return render_template(
        'modifier_incident.html',
        incident=incident,
        next_url=next_url,
        ref_bitrix_display=ref_bitrix_display,
    )

@app.route('/incidents/<int:id>/supprimer', methods=['POST'])
def supprimer_incident(id):
    incident = Incident.query.get_or_404(id)
    if not user_can_delete_incident(incident):
        abort(403)
    iid = incident.id
    db.session.delete(incident)
    db.session.commit()
    write_audit('DELETE_INCIDENT', id_operateur=current_user.id, detail=f'incident_id={iid}')
    flash(gettext('Incidencia eliminada con éxito!'), 'success')
    return redirect(url_for('incidents'))

CLIENT_SEARCH_LIMIT = 20


def _client_search_payload(client):
    return {
        'id': client.id,
        'nom': client.nom,
        'telephone': client.telephone,
        'ville': client.ville,
        'id_ciudad': client.id_ciudad,
        'adresse': client.adresse,
        'ip_router': client.ip_router,
        'ip_antea': client.ip_antea,
        'categoria': client.categoria,
        'categoria_label': categoria_cliente_label(client.categoria),
    }


# API pour les données des clients (pour l'auto-complétion)
@app.route('/api/clients-search')
def api_clients_search():
    """Recherche de clients. `q` (2 caractères minimum) ou `id`, au plus 20 lignes."""
    clients_query = scoped_clients_query()
    if request.args.get('movimiento') == '1' and not sees_all_movements():
        clients_query = clients_query.filter(Client.id_ciudad == current_user.id_ciudad)

    client_id = request.args.get('id', type=int)
    if client_id:
        clients_query = clients_query.filter(Client.id == client_id)
    else:
        term = (request.args.get('q') or '').strip()
        if len(term) < 2:
            return jsonify([])
        clients_query = clients_query.filter(
            db.or_(
                Client.nom.contains(term),
                Client.telephone.contains(term),
                Client.ville.contains(term),
                Client.adresse.contains(term),
            )
        )

    clients = clients_query.order_by(Client.nom).limit(CLIENT_SEARCH_LIMIT).all()
    return jsonify([_client_search_payload(client) for client in clients])

# API pour les données du dashboard selon la période
@app.route('/dashboard-data')
@login_required
def dashboard_data():
    """API pour récupérer les données du dashboard selon la période"""
    period = request.args.get('period', 'current_week')
    start_date, end_date = get_date_range_for_period(period)
    _ciudad_filter, _agencia_filter, ciudad_id, agencia_id = _dashboard_scope_from_request()
    
    # Construire la requête selon la période
    query = _dashboard_period_query(
        apply_incident_visibility(Incident.query),
        start_date, end_date, ciudad_id, agencia_id,
    )
    
    total_incidents, incidents_resolus, incidents_attente, incidents_bitrix = (
        _dashboard_status_totals(query)
    )
    
    # Données par opérateur pour la période
    operateurs_query = _dashboard_period_query(
        apply_incident_visibility(db.session.query(
            Operateur.id, Operateur.nom, func.count(Incident.id)
        ).join(Incident, Incident.id_operateur == Operateur.id)),
        start_date, end_date, ciudad_id, agencia_id,
    )
    
    incidents_par_operateur_raw = operateurs_query.group_by(Operateur.id, Operateur.nom).all()
    incidents_par_operateur = [[nom, count, op_id] for op_id, nom, count in incidents_par_operateur_raw]
    
    # Obtenir les 5 clients avec le plus d'incidents dans la période
    clients_recurrents_query = _dashboard_period_query(
        apply_incident_visibility(db.session.query(
            Client.id,
            Client.nom,
            Client.adresse,
            Client.categoria,
            func.count(Incident.id).label('incidents'),
            func.max(Incident.intitule).label('intitule'),
            func.max(Incident.date_heure).label('date_heure')
        ).join(Incident)),
        start_date, end_date, ciudad_id, agencia_id,
    )
    
    clients_recurrents_raw = clients_recurrents_query.group_by(
        Client.id, Client.nom, Client.adresse, Client.categoria
    ).order_by(
        func.count(Incident.id).desc()
    ).limit(5).all()
    
    # Formater les clients récurrents pour l'API
    clients_recurrents_data = []
    for client_id, nom, adresse, categoria, incidents, intitule, date_heure in clients_recurrents_raw:
        clients_recurrents_data.append({
            'id': client_id,
            'nom': nom,
            'adresse': adresse if adresse else '',
            'categoria': categoria,
            'incidents': incidents,
            'intitule': intitule if intitule else '',
            'date_heure_formatted': date_heure.strftime('%d/%m/%Y %H:%M') if date_heure else ''
        })
    
    return jsonify({
        'total_incidents': total_incidents,
        'incidents_resolus': incidents_resolus,
        'incidents_attente': incidents_attente,
        'incidents_bitrix': incidents_bitrix,
        'incidents_par_operateur': incidents_par_operateur,
        'clients_recurrents': clients_recurrents_data,
        'period_date_from': start_date.strftime('%Y-%m-%d') if start_date else '',
        'period_date_to': end_date.strftime('%Y-%m-%d') if end_date else '',
    })

# API pour les notifications d'incidents pendientes
@app.route('/api/incidents-pendientes')
@login_required
def api_incidents_pendientes():
    """API para obtener incidencias pendientes de más de 30 minutos"""
    try:
        # Calcular la fecha límite (30 minutos atrás)
        limite_tiempo = datetime.now() - timedelta(minutes=30)
        
        # Pendientes de más de 30 minutos, dentro de la visibilidad 10.4.
        # Un usuario solo recibe las que él creó. Admin y superadmin no cambian.
        incidents_pendientes = apply_incident_visibility(db.session.query(Incident, Client, Operateur))\
            .join(Client, Incident.id_client == Client.id)\
            .join(Operateur, Incident.id_operateur == Operateur.id)\
            .filter(Incident.status == 'Pendiente')\
            .filter(Incident.date_heure <= limite_tiempo)
        if not current_user.is_admin():
            incidents_pendientes = incidents_pendientes.filter(
                Incident.id_operateur == current_user.id
            )
        incidents_pendientes = incidents_pendientes.all()
        
        # Formatear los datos para la respuesta
        notifications = []
        for incident, client, operateur in incidents_pendientes:
            tiempo_transcurrido = datetime.now() - incident.date_heure
            horas = int(tiempo_transcurrido.total_seconds() // 3600)
            minutos = int((tiempo_transcurrido.total_seconds() % 3600) // 60)
            
            notifications.append({
                'id': incident.id,
                'intitule': incident.intitule,
                'client_nom': client.nom,
                'client_ville': client.ville or '',
                'operateur_nom': operateur.nom,
                'tiempo_transcurrido': f"{horas}h {minutos}m",
                'fecha_creacion': incident.date_heure.strftime('%d/%m/%Y %H:%M')
            })
        
        return jsonify({
            'success': True,
            'count': len(notifications),
            'notifications': notifications
        })
        
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e),
            'notifications': []
        }), 500


@app.route('/api/notificaciones/comentarios')
@login_required
def api_comment_notifications():
    """Notificaciones no leidas de comentarios para el usuario actual."""
    try:
        ensure_incident_notification_table()
        rows = (
            IncidentNotification.query
            .filter_by(id_destinataire=current_user.id, lue=False)
            .options(
                joinedload(IncidentNotification.incident).joinedload(Incident.client),
                joinedload(IncidentNotification.auteur),
            )
            .order_by(IncidentNotification.cree_le.desc())
            .limit(20)
            .all()
        )

        notifications = []
        for row in rows:
            incident = row.incident
            client = incident.client if incident else None
            auteur = row.auteur
            notifications.append({
                'id': row.id,
                'incident_id': row.id_incident,
                'message': row.message,
                'auteur_nom': auteur.nom if auteur else gettext('Utilisateur'),
                'client_nom': client.nom if client else '',
                'cree_le': row.cree_le.strftime('%d/%m/%Y %H:%M'),
                'url': url_for('fiche_incident', id=row.id_incident),
            })

        return jsonify({
            'success': True,
            'count': (
                IncidentNotification.query
                .filter_by(id_destinataire=current_user.id, lue=False)
                .count()
            ),
            'notifications': notifications,
        })
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e),
            'count': 0,
            'notifications': [],
        }), 500


def _coerce_chart_date(value):
    """Normalise la clé DATE renvoyée par MariaDB/SQLAlchemy en datetime.date."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value)[:10], '%Y-%m-%d').date()


# API pour les données des graphiques
@app.route('/api/incidents-par-date')
@login_required
def api_incidents_par_date():
    """API pour les données des graphiques selon la période"""
    period = request.args.get('period', 'current_week')
    start_date, end_date = get_date_range_for_period(period)
    _ciudad_filter, _agencia_filter, ciudad_id, agencia_id = _dashboard_scope_from_request()
    
    # Paramètre pour choisir le type d'affichage
    view_type = request.args.get('type', 'date')  # 'date', 'month', 'year'
    
    # Construire la requête de base
    base_filter = []
    if start_date:
        base_filter.append(Incident.date_heure >= start_date)
    if end_date:
        base_filter.append(Incident.date_heure <= end_date)
    
    if view_type == 'month':
        # Grouper par mois - compatible MySQL/MariaDB
        query = apply_incident_visibility(db.session.query(
            func.date_format(Incident.date_heure, '%Y-%m-01').label('period_key'),
            func.count(Incident.id).label('count'),
            func.sum(case((Incident.status == 'Solucionadas', 1), else_=0)).label('solucionadas'),
            func.sum(case((Incident.status == 'Bitrix', 1), else_=0)).label('bitrix'),
        ))
        if base_filter:
            query = query.filter(*base_filter)
        query = _apply_dashboard_incident_scope(query, ciudad_id, agencia_id)
        
        incidents = query.group_by(
            func.date_format(Incident.date_heure, '%Y-%m-01')
        ).order_by(
            func.date_format(Incident.date_heure, '%Y-%m-01')
        ).all()
        
        return jsonify([{
            'date': datetime.strptime(date_str, '%Y-%m-%d').strftime('%m/%Y'),
            'count': count,
            'solucionadas': int(solucionadas or 0),
            'bitrix': int(bitrix or 0),
        } for date_str, count, solucionadas, bitrix in incidents])
        
    elif view_type == 'year':
        # Grouper par année - compatible MySQL/MariaDB
        query = apply_incident_visibility(db.session.query(
            func.date_format(Incident.date_heure, '%Y-01-01').label('period_key'),
            func.count(Incident.id).label('count'),
            func.sum(case((Incident.status == 'Solucionadas', 1), else_=0)).label('solucionadas'),
            func.sum(case((Incident.status == 'Bitrix', 1), else_=0)).label('bitrix'),
        ))
        if base_filter:
            query = query.filter(*base_filter)
        query = _apply_dashboard_incident_scope(query, ciudad_id, agencia_id)
        
        incidents = query.group_by(
            func.date_format(Incident.date_heure, '%Y-01-01')
        ).order_by(
            func.date_format(Incident.date_heure, '%Y-01-01')
        ).all()
        
        return jsonify([{
            'date': datetime.strptime(date_str, '%Y-%m-%d').strftime('%Y'),
            'count': count,
            'solucionadas': int(solucionadas or 0),
            'bitrix': int(bitrix or 0),
        } for date_str, count, solucionadas, bitrix in incidents])
        
    else:
        # Par défaut : grouper par date
        query = apply_incident_visibility(db.session.query(
            func.date(Incident.date_heure).label('period_key'),
            func.count(Incident.id).label('count'),
            func.sum(case((Incident.status == 'Solucionadas', 1), else_=0)).label('solucionadas'),
            func.sum(case((Incident.status == 'Bitrix', 1), else_=0)).label('bitrix'),
        ))
        if base_filter:
            query = query.filter(*base_filter)
        query = _apply_dashboard_incident_scope(query, ciudad_id, agencia_id)
        
        incidents = query.group_by(func.date(Incident.date_heure)).order_by(func.date(Incident.date_heure)).all()

        date_keys = [_coerce_chart_date(date_obj) for date_obj, *_rest in incidents]
        notes = {}
        if date_keys:
            note_rows = apply_apreciacion_visibility(
                ApreciacionDia.query.options(
                    joinedload(ApreciacionDia.ciudad),
                    joinedload(ApreciacionDia.agencia),
                ).filter(ApreciacionDia.fecha.in_(date_keys)),
                ciudad_id,
                agencia_id,
            ).all()
            for row in note_rows:
                notes.setdefault(row.fecha, []).append(row)
            for rows in notes.values():
                rows.sort(key=lambda item: (
                    item.ciudad.nombre if item.ciudad else '',
                    item.agencia.nombre if item.agencia else '',
                    item.id,
                ))

        return jsonify([{
            'date': fecha.strftime('%d/%m'),
            'fecha': fecha.isoformat(),
            'count': count,
            'solucionadas': int(solucionadas or 0),
            'bitrix': int(bitrix or 0),
            'apreciacion': join_apreciaciones_texto(notes.get(fecha, [])),
            'apreciaciones': [apreciacion_api_item(row) for row in notes.get(fecha, [])],
        } for (date_obj, count, solucionadas, bitrix), fecha in zip(incidents, date_keys)])

def get_date_range_for_period(period):
    """Retourne les dates de début et fin selon la période sélectionnée"""
    today = datetime.now()
    
    if period == 'current_month':
        # Premier jour du mois en cours
        start_date = datetime(today.year, today.month, 1)
        return start_date, None
        
    elif period == 'current_week':
        # Début de la semaine (lundi) MAIS limité au mois en cours
        days_since_monday = today.weekday()
        week_start = today - timedelta(days=days_since_monday)
        week_start = datetime(week_start.year, week_start.month, week_start.day)
        
        # Premier jour du mois en cours
        month_start = datetime(today.year, today.month, 1)
        
        # Prendre le plus récent entre le début de semaine et le début du mois
        # Cela évite que la semaine inclue des jours du mois précédent
        start_date = max(week_start, month_start)
        return start_date, None
        
    elif period == 'last_week':
        # Semaine précédente (du lundi au dimanche)
        days_since_monday = today.weekday()
        current_week_start = today - timedelta(days=days_since_monday)
        last_week_start = current_week_start - timedelta(days=7)
        last_week_end = current_week_start - timedelta(days=1)
        start_date = datetime(last_week_start.year, last_week_start.month, last_week_start.day)
        end_date = datetime(last_week_end.year, last_week_end.month, last_week_end.day, 23, 59, 59)
        return start_date, end_date
        
    elif period == 'last_month':
        # Mois précédent
        if today.month == 1:
            start_date = datetime(today.year - 1, 12, 1)
            end_date = datetime(today.year, 1, 1) - timedelta(seconds=1)
        else:
            start_date = datetime(today.year, today.month - 1, 1)
            end_date = datetime(today.year, today.month, 1) - timedelta(seconds=1)
        return start_date, end_date
        
    elif period == 'last_3_months':
        # 3 derniers mois
        start_date = today - timedelta(days=90)
        return start_date, None
        
    elif period == 'last_6_months':
        # 6 derniers mois
        start_date = today - timedelta(days=180)
        return start_date, None
        
    elif period == 'current_year':
        # Année en cours
        start_date = datetime(today.year, 1, 1)
        return start_date, None
        
    elif period == 'all_data':
        # Toutes les données
        return None, None
        
    else:
        # Par défaut : 3 derniers mois
        start_date = today - timedelta(days=90)
        return start_date, None

def create_sample_data():
    """Créer des données d'exemple si la base est vide"""
    ensure_ciudad_agencia_seed()
    malabo = Ciudad.query.filter_by(nombre='Malabo').first()
    ag_malabo = Agencia.query.filter_by(nombre='Malabo II Cede').first()
    if not malabo or not ag_malabo:
        logger.warning('Reference ciudad/agencia introuvable, donnees d\'exemple ignorees')
        return

    if Client.query.count() == 0:
        logger.info('Creation de donnees d\'exemple')

        mid, aid = malabo.id, ag_malabo.id
        op1 = Operateur(
            nom='Carlos Rodriguez',
            telephone='555-0101',
            email='admin@demo.local',
            mot_de_passe_hash=generate_password_hash('demo'),
            id_ciudad=mid,
            id_agencia=aid,
            role=ROLE_SUPERADMIN,
            actif=True,
            cree_le=datetime.now(),
        )
        op2 = Operateur(
            nom='María González',
            telephone='555-0102',
            mot_de_passe_hash='',
            id_ciudad=mid,
            id_agencia=aid,
            role='usuario',
            actif=True,
            cree_le=datetime.now(),
        )
        op3 = Operateur(
            nom='José Martínez',
            telephone='555-0103',
            mot_de_passe_hash='',
            id_ciudad=mid,
            id_agencia=aid,
            role='usuario',
            actif=True,
            cree_le=datetime.now(),
        )

        db.session.add_all([op1, op2, op3])
        db.session.commit()

        clients_data = [
            ("Empresa ABC", "555-1001", "Av. Principal 123", "Madrid", "192.168.1.1", "10.0.0.1"),
            ("Comercial XYZ", "555-1002", "Calle Segunda 456", "Barcelona", "192.168.1.2", "10.0.0.2"),
            ("Industrias DEF", "555-1003", "Plaza Central 789", "Valencia", "192.168.1.3", "10.0.0.3"),
        ]

        clients = []
        for nom, tel, addr, ville, ip_router, ip_antea in clients_data:
            client = Client(
                nom=nom, telephone=tel, adresse=addr, ville=ville,
                ip_router=ip_router, ip_antea=ip_antea, id_ciudad=mid,
            )
            clients.append(client)
            db.session.add(client)
        
        db.session.commit()
        
        # Créer des incidents d'exemple
        import random
        statuses = ['Solucionadas', 'Pendiente', 'Bitrix']
        incidents_data = [
            "Problema de conectividad",
            "Error en el sistema de facturación", 
            "Lentitud en la red",
            "Caída del servidor principal",
            "Problemas con email corporativo",
            "Actualización de software requerida",
            "Backup no completado",
            "Error en base de datos",
            "Configuración de firewall",
            "Mantenimiento preventivo"
        ]
        
        for i in range(50):  # Crear 50 incidents d'exemple
            incident = Incident(
                id_client=random.choice(clients).id,
                intitule=random.choice(incidents_data),
                observations=f"Observaciones del incidente {i+1}",
                status=random.choice(statuses),
                id_operateur=random.choice([op1.id, op2.id, op3.id]),
                date_heure=datetime.now() - timedelta(days=random.randint(0, 90))
            )
            db.session.add(incident)
        
        db.session.commit()
        logger.info('Donnees d\'exemple creees avec succes')

# ─────────────────────────────────────────────────────────────
#  PUNTO 9 — Gestión de la base de datos
# ─────────────────────────────────────────────────────────────

@app.route('/base-de-datos')
@superadmin_required
def base_de_datos():
    """Page principale de gestion de la base de données (admin uniquement)."""
    return render_template('database.html')


@app.route('/base-de-datos/verificar', methods=['POST'])
@superadmin_required
def base_de_datos_verificar():
    """Lance la vérification de la BDD et retourne un rapport JSON."""
    try:
        # Vérification intégrée pour éviter la dépendance à un module externe absent en prod.
        db.session.execute(text('SELECT 1'))

        inspector = inspect(db.engine)
        table_names = inspector.get_table_names()
        counts = {}
        integrity = []
        foreign_keys = []
        warnings = 0
        errors = 0
        passed = 0

        for table in table_names:
            try:
                count_result = db.session.execute(text(f'SELECT COUNT(*) FROM `{table}`'))
                counts[table] = int(count_result.scalar() or 0)
                integrity.append({'table': table, 'status': 'OK', 'message': 'Tabla accesible'})
                passed += 1
            except Exception as table_error:
                counts[table] = None
                integrity.append({'table': table, 'status': 'ERROR', 'message': str(table_error)})
                errors += 1

            # Vérification simple des clés étrangères (orphans)
            try:
                for fk in inspector.get_foreign_keys(table):
                    constrained_columns = fk.get('constrained_columns') or []
                    referred_table = fk.get('referred_table')
                    referred_columns = fk.get('referred_columns') or []

                    if len(constrained_columns) != 1 or len(referred_columns) != 1 or not referred_table:
                        continue

                    local_col = constrained_columns[0]
                    ref_col = referred_columns[0]
                    fk_name = fk.get('name') or f'{table}.{local_col} -> {referred_table}.{ref_col}'

                    orphan_query = text(
                        f'''
                        SELECT COUNT(*)
                        FROM `{table}` t
                        LEFT JOIN `{referred_table}` r ON t.`{local_col}` = r.`{ref_col}`
                        WHERE t.`{local_col}` IS NOT NULL AND r.`{ref_col}` IS NULL
                        '''
                    )
                    orphans = int(db.session.execute(orphan_query).scalar() or 0)

                    status = 'OK' if orphans == 0 else 'WARNING'
                    if status == 'OK':
                        passed += 1
                    else:
                        warnings += 1

                    foreign_keys.append({
                        'name': fk_name,
                        'orphans': orphans,
                        'status': status
                    })
            except Exception as fk_error:
                warnings += 1
                foreign_keys.append({
                    'name': f'FK check failed on {table}',
                    'orphans': 0,
                    'status': 'WARNING',
                    'message': str(fk_error)
                })

        total_checks = passed + warnings + errors
        if errors > 0:
            global_status = 'ERROR'
        elif warnings > 0:
            global_status = 'WARNING'
        else:
            global_status = 'OK'

        result = {
            'host': os.environ.get('DB_HOST', 'localhost'),
            'database': os.environ.get('DB_NAME', 'fcc_001_db'),
            'timestamp': datetime.now().strftime('%d/%m/%Y %H:%M:%S'),
            'connection': {'ok': True, 'message': 'Conexión exitosa'},
            'tables': table_names,
            'counts': counts,
            'integrity': integrity,
            'foreign_keys': foreign_keys,
            'summary': {
                'status': global_status,
                'total_checks': total_checks,
                'passed': passed,
                'warnings': warnings,
                'errors': errors
            }
        }
        return jsonify({'ok': True, 'data': result})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/base-de-datos/exportar')
@superadmin_required
def base_de_datos_exportar():
    """Génère et télécharge un fichier .sql compatible HeidiSQL (admin uniquement)."""
    try:
        import sys
        from io import BytesIO
        tools_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'tools')
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        from export_database_sql import export_database

        # Générer dans un fichier temporaire puis renvoyer en téléchargement
        import tempfile
        with tempfile.NamedTemporaryFile(suffix='.sql', delete=False) as tmp:
            tmp_path = tmp.name

        output_path = export_database(output_path=tmp_path)

        with open(output_path, 'rb') as f:
            sql_bytes = f.read()

        os.unlink(tmp_path)

        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        filename = f"backup_{timestamp}.sql"

        response = make_response(sql_bytes)
        response.headers['Content-Type'] = 'application/octet-stream'
        response.headers['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response

    except Exception as e:
        flash(f'Error al exportar la base de datos: {str(e)}', 'error')
        return redirect(url_for('base_de_datos'))

if __name__ == '__main__':
    # Créer les tables et données d'exemple
    with app.app_context():
        try:
            # On ne logge pas l'URI complete (peut contenir user:pass) en INFO :
            # juste le moteur (sqlite/mysql) et le nom de base.
            uri = app.config.get('SQLALCHEMY_DATABASE_URI', '')
            engine = uri.split('://', 1)[0] if '://' in uri else uri
            logger.info('Initialisation de la base (moteur=%s)', engine)
            db.create_all()
            ensure_client_categoria_column()
            ensure_client_gps_columns()
            ensure_instalacion_foto_table()
            ensure_instalacion_foto_id_client()
            ensure_instalaciones_sitio_schema()
            ensure_operateur_firma_column()
            ensure_ciudad_agencia_seed()
            ensure_default_admin_operateur()
            if os.environ.get('INIT_SAMPLE_DATA', 'false').lower() == 'true':
                create_sample_data()
            logger.info('Base de donnees initialisee avec succes')
        except Exception as e:
            logger.error('Erreur lors de l\'initialisation: %s', e)
    
    # Démarrer l'application
    logger.info('Demarrage de l\'application sur http://localhost:5001')
    app.run(debug=True, port=5001, host='0.0.0.0') 