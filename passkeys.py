"""Passkeys WebAuthn para o único administrador do portal.

Requer PASSKEY_ORIGIN=https://dominio-publicado (sem barra final).
Não armazena imagens do rosto ou dados biométricos.
"""
import base64
import hmac
import os
import secrets
from urllib.parse import urlsplit

from flask import abort, jsonify, request, session
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers.structs import PublicKeyCredentialDescriptor, UserVerificationRequirement


def _b64url(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _decode(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def install_passkeys(app, db):
    class AdminPasskey(db.Model):
        __tablename__ = "admin_passkeys"
        id = db.Column(db.Integer, primary_key=True)
        credential_id = db.Column(db.String(1024), unique=True, nullable=False)
        public_key = db.Column(db.LargeBinary, nullable=False)
        sign_count = db.Column(db.Integer, nullable=False, default=0)

    def config():
        origin = os.environ.get("PASSKEY_ORIGIN", "").rstrip("/")
        parts = urlsplit(origin)
        if parts.scheme != "https" or not parts.hostname or parts.path not in ("", "/"):
            return None
        return origin, parts.hostname

    def csrf_ok():
        received = request.headers.get("X-CSRF-Token", "")
        expected = session.get("_csrf_token", "")
        if not expected or not hmac.compare_digest(expected, received):
            abort(400)

    def require_config():
        settings = config()
        if not settings:
            abort(503, description="Configure PASSKEY_ORIGIN com a URL HTTPS do portal.")
        return settings

    def all_credentials():
        return db.session.scalars(db.select(AdminPasskey)).all()

    @app.post("/admin/passkeys/register/options")
    def passkey_register_options():
        if not session.get("admin"):
            abort(403)
        csrf_ok()
        origin, rp_id = require_config()
        user = os.environ.get("ADMIN_USER", "").strip()
        if not user:
            abort(503)
        credentials = all_credentials()
        if len(credentials) >= 5:
            abort(409, description="Limite de cinco dispositivos atingido.")
        options = generate_registration_options(
            rp_id=rp_id,
            rp_name="Diário da Notícia",
            user_id=user.encode("utf-8"),
            user_name=user,
            exclude_credentials=[
                PublicKeyCredentialDescriptor(id=_decode(c.credential_id))
                for c in credentials
            ],
        )
        session["passkey_registration_challenge"] = _b64url(options.challenge)
        return app.response_class(options_to_json(options), mimetype="application/json")

    @app.post("/admin/passkeys/register/verify")
    def passkey_register_verify():
        if not session.get("admin"):
            abort(403)
        csrf_ok()
        origin, rp_id = require_config()
        challenge = session.pop("passkey_registration_challenge", None)
        if not challenge:
            abort(400)
        try:
            verified = verify_registration_response(
                credential=request.get_json(force=True),
                expected_challenge=_decode(challenge),
                expected_origin=origin,
                expected_rp_id=rp_id,
                require_user_verification=True,
            )
        except (ValueError, TypeError, Exception) as exc:
            app.logger.warning("Registro de passkey recusado: %s", type(exc).__name__)
            abort(400, description="Não foi possível validar o dispositivo.")
        credential_id = _b64url(verified.credential_id)
        if db.session.scalar(db.select(AdminPasskey).filter_by(credential_id=credential_id)):
            abort(409)
        db.session.add(AdminPasskey(
            credential_id=credential_id,
            public_key=verified.credential_public_key,
            sign_count=verified.sign_count,
        ))
        db.session.commit()
        return jsonify(ok=True)

    @app.post("/admin/passkeys/login/options")
    def passkey_login_options():
        csrf_ok()
        origin, rp_id = require_config()
        credentials = all_credentials()
        if not credentials:
            abort(404, description="Nenhum dispositivo cadastrado.")
        options = generate_authentication_options(
            rp_id=rp_id,
            allow_credentials=[
                PublicKeyCredentialDescriptor(id=_decode(c.credential_id))
                for c in credentials
            ],
            user_verification=UserVerificationRequirement.REQUIRED,
        )
        session["passkey_authentication_challenge"] = _b64url(options.challenge)
        return app.response_class(options_to_json(options), mimetype="application/json")

    @app.post("/admin/passkeys/login/verify")
    def passkey_login_verify():
        csrf_ok()
        origin, rp_id = require_config()
        challenge = session.pop("passkey_authentication_challenge", None)
        if not challenge:
            abort(400)
        credential = request.get_json(silent=True)
        if not isinstance(credential, dict) or not isinstance(credential.get("id"), str):
            abort(400)
        try:
            raw_id = _decode(credential["id"])
        except (ValueError, TypeError):
            abort(400)
        saved = db.session.scalar(
            db.select(AdminPasskey).filter_by(credential_id=_b64url(raw_id))
        )
        if saved is None:
            abort(403)
        try:
            verified = verify_authentication_response(
                credential=credential,
                expected_challenge=_decode(challenge),
                expected_rp_id=rp_id,
                expected_origin=origin,
                credential_public_key=saved.public_key,
                credential_current_sign_count=saved.sign_count,
                require_user_verification=True,
            )
        except Exception as exc:
            app.logger.warning("Login passkey recusado: %s", type(exc).__name__)
            abort(403)
        saved.sign_count = verified.new_sign_count
        db.session.commit()
        session.clear()
        session["admin"] = True
        session.permanent = True
        session["_csrf_token"] = secrets.token_urlsafe(32)
        return jsonify(ok=True, redirect="/admin/painel")

    @app.post("/admin/passkeys/revoke")
    def passkey_revoke():
        if not session.get("admin"):
            abort(403)
        csrf_ok()
        credential_id = (request.get_json(silent=True) or {}).get("credential_id")
        saved = db.session.scalar(db.select(AdminPasskey).filter_by(credential_id=credential_id))
        if saved is None:
            abort(404)
        db.session.delete(saved)
        db.session.commit()
        return jsonify(ok=True)

    @app.get("/admin/passkeys")
    def passkey_list():
        if not session.get("admin"):
            abort(403)
        return jsonify(credentials=[c.credential_id for c in all_credentials()])

    # Modelo isolado: não altera tabelas de notícias, patrocinadores ou usuários.
    with app.app_context():
        db.create_all()
