#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lógica de negocio — trazabilidad de materiales."""

import glob
import os
import shutil
from datetime import datetime

from sqlalchemy import desc
from sqlalchemy.orm import joinedload
from werkzeug.utils import secure_filename

MATERIAL_TIPO_LABELS = {
    'outillage': 'Herramientas',
    'material_cliente': 'Materiales de cliente',
}

SALIDA_ESTADO_LABELS = {
    'registrada': 'Registrada',
    'modificada': 'Modificada',
}

SALIDA_TIPO_LABELS = {
    'uso_interno': 'Uso interno',
    'incidencia': 'Incidencia',
    'instalacion': 'Instalación',
}

INFORME_SALIDAS_COUNT_LABELS = {
    'incidencia': 'Nº incidencias',
    'instalacion': 'Nº instalaciones',
    'uso_interno': 'Nº usos internos',
}
INFORME_SALIDAS_COUNT_LABEL_DEFAULT = 'Nº salidas'


class MaterialesValidationError(ValueError):
    """Error de validación con mensaje en español para flash."""


ALLOWED_MATERIAL_FOTO_EXTENSIONS = ('jpg', 'jpeg', 'png', 'webp')
MAX_MATERIAL_FOTO_BYTES = 2 * 1024 * 1024


def _allowed_material_foto(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_MATERIAL_FOTO_EXTENSIONS


def _project_root():
    return os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))


def _material_foto_search_dirs():
    """Dossiers où une photo peut se trouver (écriture = premier)."""
    root = _project_root()
    return [
        os.path.join(root, 'presentation', 'uploads', 'materiales'),
        os.path.join(root, 'instance', 'uploads', 'materiales'),
        os.path.join(root, 'presentation', 'static', 'materiales'),
    ]


def _material_foto_dir():
    foto_dir = _material_foto_search_dirs()[0]
    os.makedirs(foto_dir, exist_ok=True)
    return foto_dir


def resolve_material_foto_file(filename):
    """Chemin disque d'une photo, ou None si absente / nom invalide."""
    safe_name = secure_filename(filename or '')
    if not safe_name or safe_name != filename:
        return None
    for directory in _material_foto_search_dirs():
        path = os.path.join(directory, safe_name)
        if os.path.isfile(path):
            return path
    return None


def material_foto_filename(foto_path):
    if not foto_path:
        return None
    return foto_path.rsplit('/', 1)[-1]


def material_foto_url(foto_path):
    """URL publique pour afficher une photo de matériel."""
    from flask import url_for

    if not foto_path:
        return None
    fname = material_foto_filename(foto_path)
    if not fname:
        return None
    if foto_path.startswith('/uploads/materiales/'):
        return url_for('serve_material_foto', filename=fname)
    if foto_path.startswith('/static/materiales/'):
        return url_for('static', filename=f'materiales/{fname}')
    return foto_path


def migrate_material_fotos_storage():
    """Regroupe les photos vers le dossier d'uploads persistant et normalise les chemins."""
    from core.app import Material, db

    upload_dir = _material_foto_dir()
    changed = False

    for material in Material.query.filter(Material.foto.isnot(None)).all():
        if not material.foto:
            continue
        fname = material_foto_filename(material.foto)
        if not fname:
            continue

        dst = os.path.join(upload_dir, fname)
        if not os.path.isfile(dst):
            src = resolve_material_foto_file(fname)
            if src and src != dst:
                shutil.copy2(src, dst)

        if not os.path.isfile(dst):
            continue

        new_path = f'/uploads/materiales/{fname}'
        if material.foto != new_path:
            material.foto = new_path
            changed = True

    if changed:
        db.session.commit()


def _remove_material_foto_files(material_id):
    fname_pattern = f'material_{material_id}.*'
    for base_dir in _material_foto_search_dirs():
        for path in glob.glob(os.path.join(base_dir, fname_pattern)):
            try:
                os.remove(path)
            except OSError:
                pass


def save_material_foto(material, file_storage):
    """Guarda la foto de un material y actualiza material.foto."""
    if not file_storage or not file_storage.filename:
        return
    if not _allowed_material_foto(file_storage.filename):
        raise MaterialesValidationError('Formato de foto no válido (JPG, PNG, WEBP).')
    data = file_storage.read()
    if len(data) > MAX_MATERIAL_FOTO_BYTES:
        raise MaterialesValidationError('La foto es demasiado grande (máx. 2 MB).')
    ext = secure_filename(file_storage.filename).rsplit('.', 1)[-1].lower()
    _remove_material_foto_files(material.id)
    fname = f'material_{material.id}.{ext}'
    path = os.path.join(_material_foto_dir(), fname)
    with open(path, 'wb') as out:
        out.write(data)
    material.foto = f'/uploads/materiales/{fname}'


def parse_lineas_form(form):
    """Extrae pares (id_material, cantidad) desde el formulario."""
    material_ids = form.getlist('material_id[]')
    cantidades = form.getlist('cantidad[]')
    if len(material_ids) != len(cantidades):
        raise MaterialesValidationError('Datos de líneas de material incompletos.')
    if not material_ids:
        raise MaterialesValidationError('Añada al menos un material.')

    lineas = []
    seen = set()
    for raw_mid, raw_qty in zip(material_ids, cantidades):
        if not raw_mid:
            continue
        try:
            mid = int(raw_mid)
            qty = int(raw_qty)
        except (TypeError, ValueError):
            raise MaterialesValidationError('Cantidad de material inválida.')
        if qty < 1:
            raise MaterialesValidationError('La cantidad debe ser mayor que 0.')
        if mid in seen:
            raise MaterialesValidationError('El material ya está en la lista.')
        seen.add(mid)
        lineas.append((mid, qty))

    if not lineas:
        raise MaterialesValidationError('Añada al menos un material.')
    return lineas


def _restricts_movements():
    """Vrai dans une requête authentifiée qui n'est pas superadmin."""
    from flask import has_request_context
    from flask_login import current_user

    if not has_request_context():
        return False
    return bool(getattr(current_user, 'is_authenticated', False)) and not current_user.is_superadmin()


def _salida_destinatario_amplio(tipo_salida):
    """Uso interno e incidencia: técnico o atención al cliente. Instalación y el resto: solo técnico."""
    return tipo_salida in ('uso_interno', 'incidencia')


def _categorias_destinatario(tipo_salida):
    if _salida_destinatario_amplio(tipo_salida):
        return ('tecnico', 'atencion_cliente')
    return ('tecnico',)


def _validate_tecnico(tecnico_id, tipo_salida=None):
    from core.app import Operateur, normalize_categoria_operateur

    amplio = _salida_destinatario_amplio(tipo_salida)
    tecnico = Operateur.query.filter_by(id=tecnico_id, actif=True).first()
    if not tecnico:
        raise MaterialesValidationError(
            'Seleccione un destinatario válido.' if amplio else 'Seleccione un técnico válido.'
        )
    if normalize_categoria_operateur(tecnico.categoria) not in _categorias_destinatario(tipo_salida):
        raise MaterialesValidationError(
            'El usuario debe ser técnico o de atención al cliente.'
            if amplio else 'El usuario seleccionado no es un técnico.'
        )
    if _restricts_movements():
        from flask_login import current_user

        if tecnico.id_agencia != current_user.id_agencia or tecnico.id_ciudad != current_user.id_ciudad:
            raise MaterialesValidationError(
                'El destinatario no pertenece a su agencia.' if amplio else 'El técnico no pertenece a su agencia.'
            )
    return tecnico


def _validate_client(client_id):
    from core.app import Client

    if not client_id:
        return None
    client = Client.query.get(client_id)
    if not client:
        raise MaterialesValidationError('Cliente seleccionado no válido.')
    if _restricts_movements():
        from flask_login import current_user

        if client.id_ciudad != current_user.id_ciudad:
            raise MaterialesValidationError('El cliente no pertenece a su ciudad.')
    return client


def _filter_salida_ciudad(query, ciudad_id):
    """Client de la ciudad, ou uso interno du técnico de cette ciudad."""
    from core.app import MaterialSalida, Operateur, db

    if not ciudad_id:
        return query
    return query.filter(
        db.or_(
            MaterialSalida.client.has(id_ciudad=ciudad_id),
            db.and_(
                MaterialSalida.id_client.is_(None),
                Operateur.id_ciudad == ciudad_id,
            ),
        )
    )


def _validate_materials(lineas, activos_only=True):
    from core.app import Material

    for mid, _qty in lineas:
        query = Material.query.filter_by(id=mid)
        if activos_only:
            query = query.filter_by(activo=True)
        material = query.first()
        if not material:
            raise MaterialesValidationError('Uno de los materiales seleccionados no es válido.')


def parse_fecha_form(value):
    if not value:
        raise MaterialesValidationError('La fecha es obligatoria.')
    try:
        return datetime.strptime(value, '%Y-%m-%d').date()
    except ValueError:
        raise MaterialesValidationError('Formato de fecha inválido.')


def parse_observaciones_form(form):
    value = (form.get('observaciones') or '').strip()
    return value or None


def parse_tipo_salida_form(form, required=True):
    from core.app import SALIDA_TIPOS

    tipo = (form.get('tipo_salida') or '').strip()
    if not tipo:
        if required:
            raise MaterialesValidationError('Seleccione el tipo de salida.')
        return None
    if tipo not in SALIDA_TIPOS:
        raise MaterialesValidationError('Tipo de salida no válido.')
    return tipo


def _apply_tipo_salida_client_rules(tipo_salida, client_id):
    """Valida y normaliza id_client según tipo_salida."""
    if tipo_salida == 'uso_interno':
        return None
    if tipo_salida in ('incidencia', 'instalacion'):
        if not client_id:
            raise MaterialesValidationError('Seleccione un cliente.')
        return client_id
    raise MaterialesValidationError('Tipo de salida no válido.')


def create_salida(form, current_user):
    from core.app import MaterialSalida, MaterialSalidaLinea, db, write_audit

    fecha = parse_fecha_form(form.get('fecha'))
    tipo_salida = parse_tipo_salida_form(form, required=True)
    tecnico_id = form.get('id_tecnico', type=int)
    raw_client_id = form.get('id_client', type=int) or None
    if not tecnico_id:
        if tipo_salida == 'instalacion':
            raise MaterialesValidationError('Seleccione un técnico.')
        raise MaterialesValidationError('Seleccione un destinatario.')

    _validate_tecnico(tecnico_id, tipo_salida)
    client_id = _apply_tipo_salida_client_rules(tipo_salida, raw_client_id)
    if client_id:
        _validate_client(client_id)
    lineas = parse_lineas_form(form)
    _validate_materials(lineas)

    from core.services.instalaciones_service import resolve_instalacion_for_salida

    instalacion = resolve_instalacion_for_salida(tipo_salida, client_id, form)

    salida = MaterialSalida(
        fecha=fecha,
        id_tecnico=tecnico_id,
        id_client=client_id,
        tipo_salida=tipo_salida,
        id_instalacion=instalacion.id if instalacion else None,
        observaciones=parse_observaciones_form(form),
        estado='registrada',
        id_operateur_registro=current_user.id,
        fecha_registro=datetime.now(),
    )
    db.session.add(salida)
    db.session.flush()

    for mid, qty in lineas:
        db.session.add(MaterialSalidaLinea(id_salida=salida.id, id_material=mid, cantidad=qty))

    db.session.commit()
    write_audit('CREATE_MATERIAL_SALIDA', id_operateur=current_user.id, detail=f'salida_id={salida.id}')
    return salida


def update_salida(salida_id, form, current_user):
    from core.app import MaterialSalida, MaterialSalidaLinea, db, write_audit

    salida = MaterialSalida.query.get(salida_id)
    if not salida:
        raise MaterialesValidationError('Salida no encontrada.')

    fecha = parse_fecha_form(form.get('fecha'))
    tipo_salida = getattr(salida, 'tipo_salida', None) or 'uso_interno'
    tecnico_id = form.get('id_tecnico', type=int)
    raw_client_id = form.get('id_client', type=int) or None
    if not tecnico_id:
        if tipo_salida == 'instalacion':
            raise MaterialesValidationError('Seleccione un técnico.')
        raise MaterialesValidationError('Seleccione un destinatario.')

    _validate_tecnico(tecnico_id, tipo_salida)
    client_id = _apply_tipo_salida_client_rules(tipo_salida, raw_client_id)
    if client_id:
        _validate_client(client_id)
    if salida.instalacion is not None and salida.instalacion.id_client != client_id:
        raise MaterialesValidationError('El cliente no coincide con la instalación.')
    lineas = parse_lineas_form(form)
    _validate_materials(lineas, activos_only=False)

    salida.fecha = fecha
    salida.id_tecnico = tecnico_id
    salida.id_client = client_id
    salida.observaciones = parse_observaciones_form(form)
    salida.estado = 'modificada'
    salida.fecha_modificacion = datetime.now()
    salida.id_operateur_modificacion = current_user.id

    MaterialSalidaLinea.query.filter_by(id_salida=salida.id).delete()
    for mid, qty in lineas:
        db.session.add(MaterialSalidaLinea(id_salida=salida.id, id_material=mid, cantidad=qty))

    db.session.commit()
    write_audit('UPDATE_MATERIAL_SALIDA', id_operateur=current_user.id, detail=f'salida_id={salida.id}')
    return salida


def delete_salida(salida_id, current_user):
    """Supprime une salida et ses lignes. Les photos d'installation restent (id_salida → NULL)."""
    from core.app import MaterialSalida, db, write_audit

    salida = db.session.get(MaterialSalida, salida_id)
    if not salida:
        raise MaterialesValidationError('Salida no encontrada.')

    sid = salida.id
    db.session.delete(salida)
    db.session.commit()
    write_audit('DELETE_MATERIAL_SALIDA', id_operateur=current_user.id, detail=f'salida_id={sid}')
    return sid


def salidas_base_query(agencia_id=None, ciudad_id=None):
    from core.app import MaterialSalida, MaterialSalidaLinea, Operateur

    query = MaterialSalida.query.options(
        joinedload(MaterialSalida.tecnico),
        joinedload(MaterialSalida.client),
        joinedload(MaterialSalida.lineas).joinedload(MaterialSalidaLinea.material),
        joinedload(MaterialSalida.registrado_por),
        joinedload(MaterialSalida.modificado_por),
    ).join(Operateur, MaterialSalida.id_tecnico == Operateur.id)

    if agencia_id:
        query = query.filter(Operateur.id_agencia == agencia_id)
    return _filter_salida_ciudad(query, ciudad_id)


LIST_PER_PAGE_CHOICES = (50, 100, 200, 500)
DEFAULT_LIST_PER_PAGE = 50


def clamp_list_per_page(value, default=DEFAULT_LIST_PER_PAGE):
    """Alinea per_page con las listas clientes / incidencias (50, 100, 200, 500)."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    if parsed in LIST_PER_PAGE_CHOICES:
        return parsed
    return default


def apply_salida_list_filters(query, request_args):
    from core.app import Client, Material, MaterialSalida, MaterialSalidaLinea, Operateur, SALIDA_TIPOS, db

    estado = (request_args.get('estado') or '').strip()
    if estado in SALIDA_ESTADO_LABELS:
        query = query.filter(MaterialSalida.estado == estado)

    tipo_salida = (request_args.get('tipo_salida') or '').strip()
    if tipo_salida in SALIDA_TIPOS:
        query = query.filter(MaterialSalida.tipo_salida == tipo_salida)

    date_from = (request_args.get('date_from') or '').strip()
    date_to = (request_args.get('date_to') or '').strip()
    if date_from:
        try:
            query = query.filter(MaterialSalida.fecha >= datetime.strptime(date_from, '%Y-%m-%d').date())
        except ValueError:
            pass
    if date_to:
        try:
            query = query.filter(MaterialSalida.fecha <= datetime.strptime(date_to, '%Y-%m-%d').date())
        except ValueError:
            pass

    tecnico_id = request_args.get('tecnico', type=int)
    if tecnico_id:
        query = query.filter(MaterialSalida.id_tecnico == tecnico_id)

    client_id = request_args.get('client', type=int)
    if client_id:
        query = query.filter(MaterialSalida.id_client == client_id)

    material_id = request_args.get('material', type=int)
    if material_id:
        query = query.filter(MaterialSalida.lineas.any(id_material=material_id))

    search = (request_args.get('search') or '').strip()
    if search:
        clauses = [
            Operateur.nom.contains(search),
            MaterialSalida.observaciones.contains(search),
            MaterialSalida.client.has(
                db.or_(
                    Client.nom.contains(search),
                    Client.telephone.contains(search),
                )
            ),
            MaterialSalida.lineas.any(
                MaterialSalidaLinea.material.has(Material.nombre.contains(search))
            ),
        ]
        if search.isdigit():
            clauses.append(MaterialSalida.id == int(search))
        query = query.filter(db.or_(*clauses))

    return query.order_by(desc(MaterialSalida.fecha), desc(MaterialSalida.id))


def get_salidas_material_filter_options(agencia_id=None, ciudad_id=None):
    from core.app import Material, MaterialSalida, MaterialSalidaLinea, Operateur

    query = (
        Material.query.with_entities(Material.id, Material.nombre, Material.modelo)
        .join(MaterialSalidaLinea, MaterialSalidaLinea.id_material == Material.id)
        .join(MaterialSalida, MaterialSalidaLinea.id_salida == MaterialSalida.id)
        .join(Operateur, MaterialSalida.id_tecnico == Operateur.id)
    )
    if agencia_id:
        query = query.filter(Operateur.id_agencia == agencia_id)
    query = _filter_salida_ciudad(query, ciudad_id)

    rows = (
        query.distinct()
        .order_by(Material.nombre.asc(), Material.modelo.asc(), Material.id.asc())
        .all()
    )
    options = []
    for material_id, nombre, modelo in rows:
        label = nombre or f'Material #{material_id}'
        if modelo:
            label = f'{label} - {modelo}'
        options.append({'id': material_id, 'label': label})
    return options


def material_linea_copy_label(linea):
    material = linea.material
    if not material:
        return f'? x{linea.cantidad}'
    label = material.nombre
    if material.modelo:
        label = f'{label} ({material.modelo})'
    return f'{label} x{linea.cantidad}'


def salida_lineas_copy_data(salida):
    return '|'.join(material_linea_copy_label(linea) for linea in salida.lineas)


def salida_resumen_lineas(salida):
    parts = [material_linea_copy_label(linea) for linea in salida.lineas]
    return ', '.join(parts) if parts else '—'


def _alm01_departamento(destinatario):
    from core.app import categoria_operateur_label

    if not destinatario:
        return ''
    if destinatario.categoria == 'tecnico':
        departamento = 'Departamento técnico'
    else:
        departamento = categoria_operateur_label(destinatario.categoria)
    if destinatario.agencia and destinatario.agencia.nombre:
        departamento = f'{departamento} – {destinatario.agencia.nombre}'
    return departamento


def _alm01_lineas(lineas):
    rows = []
    for linea in lineas or []:
        material = linea.material
        descripcion = material.nombre if material else '—'
        if material and material.modelo:
            descripcion = f'{descripcion} ({material.modelo})'
        rows.append({'descripcion': descripcion, 'cantidad': linea.cantidad})
    return rows


def _alm01_payload(fecha, destinatario, responsable, finalidad, lineas, observaciones):
    return {
        'fecha': fecha,
        'departamento': _alm01_departamento(destinatario),
        'responsable': responsable.nom if responsable else '',
        'finalidad': finalidad,
        'lineas': _alm01_lineas(lineas),
        'observaciones': (observaciones or '').strip(),
        'solicitante': destinatario.nom if destinatario else '',
        'firma_src': destinatario.firma_src if destinatario else None,
    }


def build_solicitud_alm01(salida):
    """Datos prerrellenados del formulario ALM-01 (Solicitud de materiales)."""
    finalidad = SALIDA_TIPO_LABELS.get(salida.tipo_salida, salida.tipo_salida or '')
    if salida.tipo_salida == 'instalacion' and salida.id_instalacion:
        finalidad = f'{finalidad} #{salida.id_instalacion}'
    if salida.client and salida.client.nom:
        finalidad = f'{finalidad} – {salida.client.nom}'
    return _alm01_payload(
        salida.fecha,
        salida.tecnico,
        salida.registrado_por,
        finalidad,
        salida.lineas,
        salida.observaciones,
    )


def build_solicitud_alm01_instalacion(instalacion):
    """ALM-01 de la ficha de instalación: todo el material entregado."""
    tipo_label = 'Traslado' if instalacion.tipo == 'traslado' else 'Instalación'
    finalidad = f'{tipo_label} #{instalacion.id}'
    if instalacion.client and instalacion.client.nom:
        finalidad = f'{finalidad} – {instalacion.client.nom}'
    return _alm01_payload(
        instalacion.fecha,
        instalacion.tecnico,
        instalacion.registrado_por,
        finalidad,
        instalacion.lineas_material,
        instalacion.observaciones,
    )


def get_client_material_rows(client_id, agencia_id=None, ciudad_id=None):
    from core.app import MaterialSalida, MaterialSalidaLinea, Operateur

    query = (
        db_session_query_lineas()
        .join(MaterialSalida, MaterialSalidaLinea.id_salida == MaterialSalida.id)
        .join(Operateur, MaterialSalida.id_tecnico == Operateur.id)
        .filter(MaterialSalida.id_client == client_id)
    )
    if agencia_id:
        query = query.filter(Operateur.id_agencia == agencia_id)
    query = _filter_salida_ciudad(query, ciudad_id)
    return query.order_by(desc(MaterialSalida.fecha), desc(MaterialSalida.id)).all()


def get_tecnico_material_rows(tecnico_id, agencia_id=None, ciudad_id=None):
    from core.app import MaterialSalida, MaterialSalidaLinea, Operateur

    query = (
        db_session_query_lineas()
        .join(MaterialSalida, MaterialSalidaLinea.id_salida == MaterialSalida.id)
        .filter(MaterialSalida.id_tecnico == tecnico_id)
    )
    if agencia_id or ciudad_id:
        query = query.join(Operateur, MaterialSalida.id_tecnico == Operateur.id)
        if agencia_id:
            query = query.filter(Operateur.id_agencia == agencia_id)
        query = _filter_salida_ciudad(query, ciudad_id)
    return query.order_by(desc(MaterialSalida.fecha), desc(MaterialSalida.id)).all()


def db_session_query_lineas():
    from core.app import MaterialSalida, MaterialSalidaLinea

    return MaterialSalidaLinea.query.options(
        joinedload(MaterialSalidaLinea.salida).joinedload(MaterialSalida.tecnico),
        joinedload(MaterialSalidaLinea.salida).joinedload(MaterialSalida.client),
        joinedload(MaterialSalidaLinea.material),
    )


def build_informe_rows(date_from, date_to, agencia_id=None, filters=None, ciudad_id=None):
    from core.app import MaterialSalida, MaterialSalidaLinea, Operateur

    if not date_from or not date_to:
        raise MaterialesValidationError('Fecha desde y fecha hasta son obligatorias.')
    try:
        d_from = datetime.strptime(date_from, '%Y-%m-%d').date()
        d_to = datetime.strptime(date_to, '%Y-%m-%d').date()
    except ValueError:
        raise MaterialesValidationError('Formato de fecha inválido.')
    if d_from > d_to:
        raise MaterialesValidationError('La fecha "hasta" debe ser posterior a la fecha "desde".')

    filters = filters or {}
    _validate_informe_filters(filters, agencia_id)

    query = (
        db_session_query_lineas()
        .join(MaterialSalida, MaterialSalidaLinea.id_salida == MaterialSalida.id)
        .join(Operateur, MaterialSalida.id_tecnico == Operateur.id)
        .filter(MaterialSalida.fecha >= d_from, MaterialSalida.fecha <= d_to)
    )
    if agencia_id:
        query = query.filter(Operateur.id_agencia == agencia_id)
    query = _filter_salida_ciudad(query, ciudad_id)

    query = apply_informe_lineas_filters(query, filters)

    return query.order_by(
        desc(MaterialSalida.fecha),
        Operateur.nom.asc(),
        MaterialSalidaLinea.id.asc(),
    ).all()


def parse_informe_filters(request_args):
    """Extrae filtros opcionales del informe desde request.args."""
    from core.app import SALIDA_TIPOS

    filters = {}
    tecnico_id = request_args.get('tecnico', type=int)
    if tecnico_id:
        filters['tecnico_id'] = tecnico_id
    material_id = request_args.get('material', type=int)
    if material_id:
        filters['material_id'] = material_id
    tipo_salida = (request_args.get('tipo_salida') or '').strip()
    if tipo_salida in SALIDA_TIPOS:
        filters['tipo_salida'] = tipo_salida
    return filters


def _validate_informe_filters(filters, agencia_id=None):
    from core.app import Operateur, normalize_categoria_operateur

    tecnico_id = filters.get('tecnico_id')
    if not tecnico_id:
        return
    tecnico = Operateur.query.filter_by(id=tecnico_id, actif=True).first()
    if not tecnico or normalize_categoria_operateur(tecnico.categoria) not in ('tecnico', 'atencion_cliente'):
        raise MaterialesValidationError('Destinatario seleccionado no válido.')
    if agencia_id and tecnico.id_agencia != agencia_id:
        raise MaterialesValidationError('Destinatario no válido para su agencia.')


def apply_informe_lineas_filters(query, filters):
    from core.app import MaterialSalida, MaterialSalidaLinea

    if filters.get('tecnico_id'):
        query = query.filter(MaterialSalida.id_tecnico == filters['tecnico_id'])
    if filters.get('material_id'):
        query = query.filter(MaterialSalidaLinea.id_material == filters['material_id'])
    if filters.get('tipo_salida'):
        query = query.filter(MaterialSalida.tipo_salida == filters['tipo_salida'])
    return query


def get_informe_material_filter_options(date_from, date_to, agencia_id=None, ciudad_id=None):
    """Materiales con al menos una línea de salida en el período indicado."""
    from core.app import Material, MaterialSalida, MaterialSalidaLinea, Operateur

    if not date_from or not date_to:
        return []
    try:
        d_from = datetime.strptime(date_from, '%Y-%m-%d').date()
        d_to = datetime.strptime(date_to, '%Y-%m-%d').date()
    except ValueError:
        return []

    query = (
        Material.query.with_entities(Material.id, Material.nombre, Material.modelo)
        .join(MaterialSalidaLinea, MaterialSalidaLinea.id_material == Material.id)
        .join(MaterialSalida, MaterialSalidaLinea.id_salida == MaterialSalida.id)
        .join(Operateur, MaterialSalida.id_tecnico == Operateur.id)
        .filter(MaterialSalida.fecha >= d_from, MaterialSalida.fecha <= d_to)
    )
    if agencia_id:
        query = query.filter(Operateur.id_agencia == agencia_id)
    query = _filter_salida_ciudad(query, ciudad_id)

    rows = (
        query.distinct()
        .order_by(Material.nombre.asc(), Material.modelo.asc(), Material.id.asc())
        .all()
    )
    options = []
    for material_id, nombre, modelo in rows:
        label = nombre or f'Material #{material_id}'
        if modelo:
            label = f'{label} - {modelo}'
        options.append({'id': material_id, 'label': label})
    return options


def build_informe_material_aggregates(lineas):
    """Agrupa cantidades por material (orden alfabético)."""
    totals = {}
    for linea in lineas:
        mid = linea.id_material or 0
        if mid not in totals:
            totals[mid] = {
                'material_id': mid,
                'label': _informe_group_label_material(linea),
                'cantidad_total': 0,
            }
        totals[mid]['cantidad_total'] += linea.cantidad
    return sorted(totals.values(), key=lambda row: row['label'].lower())


def build_informe_resumen(lineas, filters=None):
    """Resumen: recuento de salidas, materiales distintos y totales por material."""
    filters = filters or {}
    salida_ids = set()
    material_ids = set()
    for linea in lineas:
        if linea.salida:
            salida_ids.add(linea.salida.id)
        if linea.id_material:
            material_ids.add(linea.id_material)

    tipo = filters.get('tipo_salida')
    return {
        'salidas_count': len(salida_ids),
        'salidas_count_label': INFORME_SALIDAS_COUNT_LABELS.get(
            tipo, INFORME_SALIDAS_COUNT_LABEL_DEFAULT,
        ),
        'materiales_distintos': len(material_ids),
        'material_rows': build_informe_material_aggregates(lineas),
    }


def build_informe_page_data(date_from, date_to, agencia_id=None, filters=None, ciudad_id=None):
    """Datos de la página informe: líneas de detalle + bloque resumen."""
    filters = filters or {}
    lineas = build_informe_rows(date_from, date_to, agencia_id, filters=filters, ciudad_id=ciudad_id)
    resumen = build_informe_resumen(lineas, filters)
    return lineas, resumen


def _informe_group_label_material(linea):
    material = linea.material
    if not material:
        return 'Material desconocido'
    label = material.nombre or f'Material #{linea.id_material}'
    if material.modelo:
        label = f'{label} ({material.modelo})'
    return label


def create_material(form, current_user, foto_file=None):
    from core.app import Material, MATERIAL_TIPOS, db, write_audit

    nombre = (form.get('nombre') or '').strip()
    tipo = (form.get('tipo') or '').strip()
    descripcion = (form.get('descripcion') or '').strip() or None
    modelo = (form.get('modelo') or '').strip() or None
    activo = form.get('activo') == 'on' or form.get('activo') == '1'
    if not nombre:
        raise MaterialesValidationError('El nombre es obligatorio.')
    if tipo not in MATERIAL_TIPOS:
        raise MaterialesValidationError('Tipo de material inválido.')
    if Material.query.filter_by(nombre=nombre, tipo=tipo).first():
        raise MaterialesValidationError('Ya existe un material con este nombre y tipo.')

    material = Material(
        nombre=nombre,
        descripcion=descripcion,
        modelo=modelo,
        tipo=tipo,
        activo=activo,
        creado_le=datetime.now(),
    )
    db.session.add(material)
    db.session.flush()
    if foto_file and foto_file.filename:
        save_material_foto(material, foto_file)
        material.modificado_le = datetime.now()
    db.session.commit()
    write_audit('CREATE_MATERIAL', id_operateur=current_user.id, detail=f'material_id={material.id}')
    return material


def update_material(material_id, form, current_user, foto_file=None):
    from core.app import Material, MATERIAL_TIPOS, db, write_audit

    material = Material.query.get_or_404(material_id)
    nombre = (form.get('nombre') or '').strip()
    tipo = (form.get('tipo') or '').strip()
    descripcion = (form.get('descripcion') or '').strip() or None
    modelo = (form.get('modelo') or '').strip() or None
    activo = form.get('activo') == 'on' or form.get('activo') == '1'
    if not nombre:
        raise MaterialesValidationError('El nombre es obligatorio.')
    if tipo not in MATERIAL_TIPOS:
        raise MaterialesValidationError('Tipo de material inválido.')

    dup = Material.query.filter(
        Material.nombre == nombre,
        Material.tipo == tipo,
        Material.id != material.id,
    ).first()
    if dup:
        raise MaterialesValidationError('Ya existe un material con este nombre y tipo.')

    material.nombre = nombre
    material.descripcion = descripcion
    material.modelo = modelo
    material.tipo = tipo
    material.activo = activo
    if foto_file and foto_file.filename:
        save_material_foto(material, foto_file)
    material.modificado_le = datetime.now()
    db.session.commit()
    write_audit('UPDATE_MATERIAL', id_operateur=current_user.id, detail=f'material_id={material.id}')
    return material
