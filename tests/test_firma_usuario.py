#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests — firma PNG del usuario y nota de entrega."""

import os
import unittest
from datetime import date
from io import BytesIO

os.environ['FLASK_ENV'] = 'testing'
os.environ['WTF_CSRF_ENABLED'] = 'false'

from flask_login import login_user  # noqa: E402
from werkzeug.datastructures import FileStorage  # noqa: E402
from werkzeug.exceptions import Forbidden  # noqa: E402
from werkzeug.security import generate_password_hash  # noqa: E402

from core.app import (  # noqa: E402
    Agencia,
    Ciudad,
    MaterialSalida,
    Operateur,
    _firma_file_path,
    app,
    db,
    ensure_ciudad_agencia_seed,
)

# PNG 1×1 transparente
PNG_1X1 = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01'
    b'\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82'
)


class FirmaUsuarioTests(unittest.TestCase):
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
        cls.superadmin = Operateur(
            nom='superadmin_firma',
            telephone='240400001',
            email='superadmin_firma@example.com',
            mot_de_passe_hash=generate_password_hash('secret'),
            id_ciudad=ciudad.id,
            id_agencia=agencia.id,
            role='superadmin',
            actif=True,
        )
        cls.admin = Operateur(
            nom='admin_firma',
            telephone='240400002',
            email='admin_firma@example.com',
            mot_de_passe_hash=generate_password_hash('secret'),
            id_ciudad=ciudad.id,
            id_agencia=agencia.id,
            role='admin',
            actif=True,
        )
        cls.usuario = Operateur(
            nom='usuario_firma',
            telephone='240400003',
            email='usuario_firma@example.com',
            mot_de_passe_hash=generate_password_hash('secret'),
            id_ciudad=ciudad.id,
            id_agencia=agencia.id,
            role='usuario',
            categoria='tecnico',
            actif=True,
        )
        db.session.add_all([cls.superadmin, cls.admin, cls.usuario])
        db.session.commit()

    @classmethod
    def tearDownClass(cls):
        for user in (cls.superadmin, cls.admin, cls.usuario):
            path = _firma_file_path(user.id)
            if os.path.isfile(path):
                os.remove(path)
        db.session.remove()
        db.drop_all()
        cls.ctx.pop()

    def tearDown(self):
        for user in (self.superadmin, self.admin, self.usuario):
            path = _firma_file_path(user.id)
            if os.path.isfile(path):
                os.remove(path)
            user.firma_url = None
        db.session.commit()

    def _html(self, result):
        if hasattr(result, 'get_data'):
            return result.get_data(as_text=True)
        return result

    def _upload(self, actor, user_id, filename, data):
        storage = FileStorage(stream=BytesIO(data), filename=filename)
        with self.app.test_request_context(
            f'/usuarios/{user_id}/firma',
            method='POST',
            data={'firma': storage},
            content_type='multipart/form-data',
        ):
            login_user(actor)
            return self.app.view_functions['upload_firma_usuario'](user_id=user_id)

    def test_perfil_muestra_campo_firma(self):
        with self.app.test_request_context('/perfil'):
            login_user(self.usuario)
            html = self._html(self.app.view_functions['perfil']())
        self.assertIn('Firma', html)
        self.assertIn('name="firma"', html)
        self.assertIn('PNG con fondo transparente', html)

    def test_usuario_sube_png(self):
        response = self._upload(self.usuario, self.usuario.id, 'firma.png', PNG_1X1)
        self.assertEqual(response.status_code, 302)
        db.session.refresh(self.usuario)
        self.assertEqual(self.usuario.firma_url, f'/uploads/firmas/firma_{self.usuario.id}.png')
        self.assertTrue(os.path.isfile(_firma_file_path(self.usuario.id)))

    def test_rechaza_jpg(self):
        response = self._upload(self.usuario, self.usuario.id, 'firma.jpg', b'\xff\xd8\xff fake jpeg')
        self.assertEqual(response.status_code, 302)
        db.session.refresh(self.usuario)
        self.assertIsNone(self.usuario.firma_url)
        self.assertFalse(os.path.isfile(_firma_file_path(self.usuario.id)))

    def test_rechaza_png_falso(self):
        response = self._upload(self.usuario, self.usuario.id, 'firma.png', b'not-a-png')
        self.assertEqual(response.status_code, 302)
        db.session.refresh(self.usuario)
        self.assertIsNone(self.usuario.firma_url)

    def test_usuario_no_sube_firma_ajena(self):
        with self.assertRaises(Forbidden):
            self._upload(self.usuario, self.admin.id, 'firma.png', PNG_1X1)

    def test_admin_no_sube_firma_ajena(self):
        with self.assertRaises(Forbidden):
            self._upload(self.admin, self.usuario.id, 'firma.png', PNG_1X1)

    def test_superadmin_sube_firma_de_otro(self):
        response = self._upload(self.superadmin, self.usuario.id, 'sello.png', PNG_1X1)
        self.assertEqual(response.status_code, 302)
        db.session.refresh(self.usuario)
        self.assertTrue(self.usuario.firma_url)

    def test_eliminar_firma(self):
        self._upload(self.usuario, self.usuario.id, 'firma.png', PNG_1X1)
        with self.app.test_request_context(
            f'/usuarios/{self.usuario.id}/firma/eliminar',
            method='POST',
        ):
            login_user(self.usuario)
            response = self.app.view_functions['eliminar_firma_usuario'](user_id=self.usuario.id)
        self.assertEqual(response.status_code, 302)
        db.session.refresh(self.usuario)
        self.assertIsNone(self.usuario.firma_url)
        self.assertFalse(os.path.isfile(_firma_file_path(self.usuario.id)))

    def test_nota_muestra_firma_en_autorizado_por(self):
        self._upload(self.admin, self.admin.id, 'firma.png', PNG_1X1)
        salida = MaterialSalida(
            fecha=date.today(),
            id_tecnico=self.usuario.id,
            id_client=None,
            estado='registrada',
            id_operateur_registro=self.admin.id,
            tipo_salida='uso_interno',
        )
        db.session.add(salida)
        db.session.commit()
        with self.app.test_request_context(f'/materiales/salidas/{salida.id}'):
            login_user(self.admin)
            html = self._html(
                self.app.view_functions['materiales_salida_detalle'](salida_id=salida.id)
            )
        self.assertIn('Autorizado por', html)
        self.assertIn(f'/uploads/firmas/firma_{self.admin.id}.png', html)
        self.assertIn('salida-bl__sign-img', html)
        self.assertNotIn(f'/uploads/firmas/firma_{self.usuario.id}.png', html)

    def test_usuario_no_ve_firma_ajena(self):
        self._upload(self.admin, self.admin.id, 'firma.png', PNG_1X1)
        with self.app.test_request_context(f'/uploads/firmas/firma_{self.admin.id}.png'):
            login_user(self.usuario)
            with self.assertRaises(Forbidden):
                self.app.view_functions['serve_firma_usuario'](
                    filename=f'firma_{self.admin.id}.png'
                )

    def test_admin_ve_firma_ajena(self):
        self._upload(self.usuario, self.usuario.id, 'firma.png', PNG_1X1)
        with self.app.test_request_context(f'/uploads/firmas/firma_{self.usuario.id}.png'):
            login_user(self.admin)
            response = self.app.view_functions['serve_firma_usuario'](
                filename=f'firma_{self.usuario.id}.png'
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, 'image/png')
            response.close()
