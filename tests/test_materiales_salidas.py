#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests — paginación de Salidas de material (mismo esquema que clientes/incidencias)."""

import os
import unittest
from datetime import date
from types import SimpleNamespace

os.environ['FLASK_ENV'] = 'testing'
os.environ['WTF_CSRF_ENABLED'] = 'false'

from flask_login import login_user  # noqa: E402
from werkzeug.security import generate_password_hash  # noqa: E402

from werkzeug.exceptions import Forbidden, NotFound  # noqa: E402

from werkzeug.datastructures import MultiDict  # noqa: E402

from core.app import (  # noqa: E402
    Agencia,
    Ciudad,
    Client,
    Material,
    MaterialSalida,
    MaterialSalidaLinea,
    Operateur,
    app,
    db,
    ensure_ciudad_agencia_seed,
)
from core.services.materiales_service import (  # noqa: E402
    MaterialesValidationError,
    _validate_tecnico,
    build_solicitud_alm01,
    create_salida,
)


class MaterialesSalidasPaginationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = app
        cls.app.config['TESTING'] = True
        cls.app.config['WTF_CSRF_ENABLED'] = False
        cls.app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
        cls.ctx = cls.app.app_context()
        cls.ctx.push()
        db.create_all()
        ensure_ciudad_agencia_seed()
        ciudad = Ciudad.query.first()
        agencia = Agencia.query.first()
        cls.admin = Operateur(
            nom='admin_salidas',
            telephone='240300001',
            email='admin_salidas@example.com',
            mot_de_passe_hash=generate_password_hash('secret'),
            id_ciudad=ciudad.id,
            id_agencia=agencia.id,
            role='admin',
            actif=True,
        )
        cls.tecnico = Operateur(
            nom='Tecnico Salidas',
            telephone='240300002',
            email='tec_salidas@example.com',
            mot_de_passe_hash=generate_password_hash('secret'),
            id_ciudad=ciudad.id,
            id_agencia=agencia.id,
            role='usuario',
            categoria='tecnico',
            actif=True,
        )
        cls.ac = Operateur(
            nom='AC Salidas',
            telephone='240300003',
            email='ac_salidas@example.com',
            mot_de_passe_hash=generate_password_hash('secret'),
            id_ciudad=ciudad.id,
            id_agencia=agencia.id,
            role='usuario',
            categoria='atencion_cliente',
            actif=True,
        )
        cls.material = Material(nombre='Cable test salida', tipo='material_cliente', activo=True)
        cls.client = Client(
            nom='Cliente Salidas',
            telephone='240300004',
            adresse='Calle 1',
            ville='Malabo',
            id_ciudad=ciudad.id,
        )
        db.session.add_all([cls.admin, cls.tecnico, cls.ac, cls.material, cls.client])
        db.session.commit()
        extras = [
            MaterialSalida(
                fecha=date.today(),
                id_tecnico=cls.tecnico.id,
                id_client=None,
                estado='registrada',
                id_operateur_registro=cls.admin.id,
                tipo_salida='uso_interno',
            )
            for _ in range(51)
        ]
        db.session.add_all(extras)
        db.session.commit()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        db.drop_all()
        cls.ctx.pop()

    def _html(self, query_string='/materiales/salidas'):
        with self.app.test_request_context(query_string):
            login_user(self.admin)
            html = self.app.view_functions['materiales_salidas']()
            if hasattr(html, 'get_data'):
                html = html.get_data(as_text=True)
            return html

    def test_per_page_invalido_cae_a_50(self):
        html = self._html('/materiales/salidas?per_page=25')
        self.assertIn('name="per_page"', html)
        self.assertIn('option value="50" selected', html)

    def test_filtros_reproducen_botones_incidencias(self):
        html = self._html()
        self.assertIn('Filtros de búsqueda', html)
        self.assertIn('formFiltrosSalidas', html)
        self.assertIn('name="search"', html)
        self.assertIn('Recordar filtros', html)
        self.assertIn('Buscar', html)
        self.assertIn('Reiniciar', html)
        self.assertIn('printReport()', html)
        self.assertIn('/materiales/salidas/export.xlsx', html)
        self.assertIn('materiales_salidas_export_xlsx', app.view_functions)

    def test_export_xlsx_pagina_actual(self):
        with self.app.test_request_context('/materiales/salidas/export.xlsx?per_page=50'):
            login_user(self.admin)
            response = self.app.view_functions['materiales_salidas_export_xlsx']()
            self.assertEqual(response.mimetype, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
            self.assertTrue(response.headers.get('Content-Disposition', '').startswith('attachment'))

    def test_paginacion_numerada_conserva_filtros(self):
        html = self._html('/materiales/salidas?tipo_salida=uso_interno&per_page=50')
        self.assertIn('pagination', html)
        self.assertIn('page=2', html)
        self.assertIn('tipo_salida=uso_interno', html)
        self.assertIn('per_page=50', html)
        self.assertIn('Mostrando', html)

    def test_lista_admin_muestra_eliminar(self):
        html = self._html()
        self.assertIn('confirmerSuppressionSalida', html)
        self.assertIn('confirmEliminarSalidaModal', html)
        self.assertIn('fa-trash', html)

    def test_admin_elimina_salida_y_lineas(self):
        material = Material(nombre='Router test eliminar', tipo='material_cliente', activo=True)
        db.session.add(material)
        db.session.flush()
        salida = MaterialSalida(
            fecha=date.today(),
            id_tecnico=self.tecnico.id,
            id_client=None,
            estado='registrada',
            id_operateur_registro=self.admin.id,
            tipo_salida='uso_interno',
        )
        db.session.add(salida)
        db.session.flush()
        db.session.add(MaterialSalidaLinea(id_salida=salida.id, id_material=material.id, cantidad=2))
        db.session.commit()
        sid = salida.id

        with self.app.test_request_context(
            f'/materiales/salidas/{sid}/supprimer',
            method='POST',
        ):
            login_user(self.admin)
            response = self.app.view_functions['materiales_salida_supprimer'](salida_id=sid)

        self.assertEqual(response.status_code, 302)
        self.assertIsNone(db.session.get(MaterialSalida, sid))
        self.assertEqual(MaterialSalidaLinea.query.filter_by(id_salida=sid).count(), 0)

    def _salida_form(self, **values):
        data = MultiDict()
        for key, value in values.items():
            data.add(key, value)
        return data

    def test_uso_interno_acepta_atencion_cliente(self):
        salida = create_salida(self._salida_form(
            fecha=date.today().isoformat(),
            id_tecnico=str(self.ac.id),
            tipo_salida='uso_interno',
            **{'material_id[]': str(self.material.id), 'cantidad[]': '1'},
        ), self.admin)
        self.assertEqual(salida.id_tecnico, self.ac.id)
        self.assertIsNone(salida.id_client)

    def test_incidencia_acepta_atencion_cliente(self):
        salida = create_salida(self._salida_form(
            fecha=date.today().isoformat(),
            id_tecnico=str(self.ac.id),
            id_client=str(self.client.id),
            tipo_salida='incidencia',
            **{'material_id[]': str(self.material.id), 'cantidad[]': '2'},
        ), self.admin)
        self.assertEqual(salida.id_tecnico, self.ac.id)
        self.assertEqual(salida.id_client, self.client.id)

    def test_instalacion_rechaza_atencion_cliente(self):
        with self.assertRaises(MaterialesValidationError) as ctx:
            create_salida(self._salida_form(
                fecha=date.today().isoformat(),
                id_tecnico=str(self.ac.id),
                id_client=str(self.client.id),
                tipo_salida='instalacion',
                **{'material_id[]': str(self.material.id), 'cantidad[]': '1'},
            ), self.admin)
        self.assertIn('técnico', str(ctx.exception))
        db.session.rollback()

    def test_instalacion_y_llamada_sin_tipo_siguen_en_tecnico(self):
        with self.assertRaises(MaterialesValidationError):
            _validate_tecnico(self.ac.id)
        with self.assertRaises(MaterialesValidationError):
            _validate_tecnico(self.ac.id, 'instalacion')
        self.assertEqual(_validate_tecnico(self.tecnico.id).id, self.tecnico.id)
        self.assertEqual(_validate_tecnico(self.ac.id, 'uso_interno').id, self.ac.id)

    def test_api_busqueda_destinatario(self):
        with self.app.test_request_context('/api/tecnicos-search'):
            login_user(self.admin)
            solo = self.app.view_functions['api_tecnicos_search']().get_json()
        ids_solo = {item['id'] for item in solo}
        self.assertIn(self.tecnico.id, ids_solo)
        self.assertNotIn(self.ac.id, ids_solo)

        with self.app.test_request_context(
            '/api/tecnicos-search?categorias=tecnico,atencion_cliente'
        ):
            login_user(self.admin)
            ambos = self.app.view_functions['api_tecnicos_search']().get_json()
        ac = next(item for item in ambos if item['id'] == self.ac.id)
        self.assertEqual(ac['categoria'], 'atencion_cliente')
        self.assertEqual(ac['categoria_label'], 'Atención al cliente')

    def test_lista_muestra_destinatario_y_atencion_cliente(self):
        html = self._html()
        self.assertIn('Destinatario', html)
        self.assertIn('AC Salidas — Atención al cliente', html)
        self.assertNotIn('>Técnico<', html)

    def test_informe_muestra_destinatario(self):
        with self.app.test_request_context('/materiales/informe'):
            login_user(self.admin)
            html = self.app.view_functions['materiales_informe']()
        self.assertIn('Destinatario', html)
        self.assertIn('AC Salidas — Atención al cliente', html)

    def test_ficha_materiales_atencion_cliente(self):
        with self.app.test_request_context(f'/tecnicos/{self.ac.id}/ficha'):
            login_user(self.admin)
            html = self.app.view_functions['tecnico_ficha'](tecnico_id=self.ac.id)
        self.assertIn('Datos de atención al cliente', html)
        self.assertIn('AC Salidas', html)
        self.assertIn('Materiales asignados', html)

    def test_usuario_no_puede_eliminar_salida(self):
        salida = MaterialSalida.query.first()
        with self.app.test_request_context(
            f'/materiales/salidas/{salida.id}/supprimer',
            method='POST',
        ):
            login_user(self.tecnico)
            with self.assertRaises(Forbidden):
                self.app.view_functions['materiales_salida_supprimer'](salida_id=salida.id)

    def _solicitud(self, salida_id, user=None):
        with self.app.test_request_context(f'/materiales/salidas/{salida_id}/solicitud'):
            login_user(user or self.admin)
            return self.app.view_functions['materiales_salida_solicitud'](salida_id=salida_id)

    def test_solicitud_alm01_prerrellenada(self):
        salida = create_salida(self._salida_form(
            fecha='2026-12-29',
            id_tecnico=str(self.tecnico.id),
            id_client=str(self.client.id),
            tipo_salida='incidencia',
            observaciones='Cambio <b>urgente</b>',
            **{'material_id[]': str(self.material.id), 'cantidad[]': '3'},
        ), self.admin)
        self.tecnico.firma_url = '/uploads/firmas/firma_destinatario.png'
        self.admin.firma_url = '/uploads/firmas/firma_autor.png'
        db.session.commit()
        try:
            html = self._solicitud(salida.id)
        finally:
            self.tecnico.firma_url = None
            self.admin.firma_url = None
            db.session.commit()

        self.assertIn('data-alm="numero">&nbsp;<', html)
        self.assertIn('data-alm="fecha">29 / 12 / 2026<', html)
        self.assertIn(f'data-alm="departamento">Departamento técnico – {self.tecnico.agencia.nombre}<', html)
        self.assertIn('data-alm="responsable">admin_salidas<', html)
        self.assertIn('data-alm="finalidad">Incidencia – Cliente Salidas<', html)
        self.assertIn('<td>Cable test salida</td>', html)
        self.assertIn('<td class="alm-doc__qty">3</td>', html)
        self.assertIn('Cambio &lt;b&gt;urgente&lt;/b&gt;', html)
        self.assertIn('data-alm="solicitante">Tecnico Salidas<', html)
        self.assertIn('firma_destinatario.png', html)
        self.assertNotIn('firma_autor.png', html)
        self.assertIn('Aprobado parcialmente', html)

        with self.app.test_request_context(f'/materiales/salidas/{salida.id}'):
            login_user(self.admin)
            detalle = self.app.view_functions['materiales_salida_detalle'](salida_id=salida.id)
        self.assertIn(f'/materiales/salidas/{salida.id}/solicitud', detalle)

    def test_solicitud_alm01_otros_tipos(self):
        interna = MaterialSalida(
            fecha=date.today(), id_tecnico=self.ac.id, estado='registrada',
            id_operateur_registro=self.admin.id, tipo_salida='uso_interno',
        )
        db.session.add(interna)
        db.session.commit()
        datos = build_solicitud_alm01(interna)
        self.assertTrue(datos['departamento'].startswith('Atención al cliente'))
        self.assertEqual(datos['finalidad'], 'Uso interno')
        self.assertNotIn('alm-doc__sign-img', self._solicitud(interna.id))

        instalacion = SimpleNamespace(
            id=1, fecha=date.today(), tipo_salida='instalacion', id_instalacion=12,
            client=self.client, tecnico=self.tecnico, registrado_por=self.admin,
            lineas=[], observaciones=None,
        )
        self.assertEqual(
            build_solicitud_alm01(instalacion)['finalidad'],
            'Instalación #12 – Cliente Salidas',
        )

    def test_solicitud_alm01_respeta_permisos(self):
        salida = MaterialSalida.query.first()
        with self.assertRaises(Forbidden):
            self._solicitud(salida.id, self.tecnico)
        otra = Agencia.query.filter(Agencia.id != self.admin.id_agencia).first()
        ajeno = Operateur(
            nom='admin_ajeno', telephone='240300009', email='ajeno@example.com',
            mot_de_passe_hash='x', id_ciudad=otra.id_ciudad, id_agencia=otra.id,
            role='admin', actif=True,
        )
        db.session.add(ajeno)
        db.session.commit()
        with self.assertRaises(NotFound):
            self._solicitud(salida.id, ajeno)


if __name__ == '__main__':
    unittest.main()
