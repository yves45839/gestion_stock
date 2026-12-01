"""Envoi d'e-mails par l'API Galon Mail (Galon ne propose pas de SMTP)."""

from __future__ import annotations

import uuid

import requests
from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend


class GalonMailError(Exception):
    """Refus de Galon Mail, avec son message lisible."""


class GalonMailBackend(BaseEmailBackend):
    """Backend e-mail Django : chaque message est confié à l'API Galon Mail."""

    def send_messages(self, email_messages):
        sent = 0
        for message in email_messages or []:
            try:
                self._send(message)
                sent += 1
            except Exception:
                if not self.fail_silently:
                    raise
        return sent

    def _send(self, message) -> None:
        recipients = list(message.to)
        if not recipients:
            raise GalonMailError("Aucun destinataire.")
        payload = {
            "from_email": message.from_email or settings.DEFAULT_FROM_EMAIL,
            "to": recipients,
            "subject": message.subject,
            "text": message.body,
        }
        if message.cc:
            payload["cc"] = list(message.cc)
        if message.bcc:
            payload["bcc"] = list(message.bcc)
        if message.reply_to:
            payload["reply_to"] = message.reply_to[0]
        for content, mimetype in getattr(message, "alternatives", []) or []:
            if mimetype == "text/html":
                payload["html"] = content
        response = requests.post(
            f"{settings.GALON_API_BASE.rstrip('/')}/emails",
            headers={
                "Authorization": f"Bearer {settings.GALON_MAIL_API_KEY}",
                # Une clé par message : une nouvelle tentative réseau ne crée pas de doublon.
                "Idempotency-Key": message.extra_headers.get("Idempotency-Key") or f"gestion-stock-{uuid.uuid4()}",
            },
            json=payload,
            timeout=20,
        )
        if response.status_code >= 400:
            raise GalonMailError(self._error_text(response))

    @staticmethod
    def _error_text(response) -> str:
        explanations = {
            "mail_no_verified_domain": "Aucun domaine d'envoi n'est encore vérifié chez Galon Mail.",
            "mail_sender_not_allowed": "L'adresse d'expédition n'appartient pas à un domaine vérifié chez Galon Mail.",
            "mail_subscription_inactive": "Aucune offre Galon Mail n'est active (l'offre gratuite suffit).",
            "mail_account_not_ready": "La mise en route de Galon Mail n'est pas terminée.",
            "mail_account_suspended": "L'envoi est suspendu sur ce compte Galon Mail.",
            "mail_budget_exceeded": "Le quota ou le budget Galon Mail est atteint.",
            "api_key_invalid": "La clé Galon Mail est invalide ou révoquée.",
            "scope_missing": "La clé Galon Mail n'a pas le droit d'envoyer (mail:send).",
            "email_address_invalid": "Une adresse e-mail est invalide.",
        }
        try:
            detail = response.json().get("detail") or {}
        except ValueError:
            detail = {}
        if isinstance(detail, dict):
            code = detail.get("code", "")
            return explanations.get(code) or detail.get("message") or f"Galon Mail a répondu {response.status_code}."
        return f"Galon Mail a répondu {response.status_code}."
