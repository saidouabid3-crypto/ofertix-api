from __future__ import annotations

import asyncio
import logging

from core.firebase import db
from services.device_push_service import token_is_bound_to

logger = logging.getLogger("ofertix.push")

_SUPPORTED_LANGS = {"en", "es", "ar", "fr"}

_TITLE: dict[str, str] = {
    "en": "Listed price alert",
    "es": "Alerta de precio del catálogo",
    "ar": "تنبيه سعر الكتالوج",
    "fr": "Alerte de prix du catalogue",
}

_BODY: dict[str, str] = {
    "en": "{name}: listed at {new:.2f} {currency}. Check the store.",
    "es": "{name}: precio anunciado {new:.2f} {currency}. Compruébalo en la tienda.",
    "ar": "{name}: السعر المعروض {new:.2f} {currency}. تحقق من السعر في المتجر.",
    "fr": "{name} : prix affiché {new:.2f} {currency}. Vérifiez en boutique.",
}

_MESSAGE_TITLE: dict[str, str] = {
    "en": "New message",
    "es": "Nuevo mensaje",
    "ar": "رسالة جديدة",
    "fr": "Nouveau message",
}

_MESSAGE_BODY: dict[str, str] = {
    "en": "{sender}: new message about {listing}",
    "es": "{sender}: nuevo mensaje sobre {listing}",
    "ar": "{sender}: رسالة جديدة بخصوص {listing}",
    "fr": "{sender} : nouveau message concernant {listing}",
}

_OFFER_TITLE: dict[str, str] = {
    "en": "New offer",
    "es": "Nueva oferta",
    "ar": "عرض جديد",
    "fr": "Nouvelle offre",
}

_OFFER_BODY: dict[str, str] = {
    "en": "{sender} made an offer on {listing}",
    "es": "{sender} hizo una oferta por {listing}",
    "ar": "قدّم {sender} عرضًا على {listing}",
    "fr": "{sender} a fait une offre sur {listing}",
}

_REEL_MESSAGE_BODY: dict[str, str] = {
    "en": "{sender}: new message about your reel",
    "es": "{sender}: nuevo mensaje sobre tu Reel",
    "ar": "{sender}: رسالة جديدة بخصوص Reel",
    "fr": "{sender} : nouveau message concernant votre reel",
}

_DIRECT_MESSAGE_BODY: dict[str, str] = {
    "en": "{sender}: new message",
    "es": "{sender}: nuevo mensaje",
    "ar": "{sender}: رسالة جديدة",
    "fr": "{sender} : nouveau message",
}


class PushNotificationService:
    async def notify_price_drop(
        self,
        *,
        recipient_uid: str,
        product_id: str,
        product_name: str,
        old_price: float,
        new_price: float,
        currency: str,
    ) -> int:
        uid = recipient_uid.strip()
        if not uid:
            return 0
        try:
            profile = await asyncio.to_thread(self._user_profile, uid)
        except Exception as exc:
            logger.debug("notify_price_drop: could not read profile: %s", type(exc).__name__)
            return 0

        lang = profile["language"]
        title = _TITLE.get(lang, _TITLE["en"])
        body = _BODY.get(lang, _BODY["en"]).format(
            name=product_name, new=new_price, currency=currency,
        )
        data = {
            "type": "price_drop",
            "productId": product_id,
            "oldPrice": str(old_price),
            "newPrice": str(new_price),
            "currency": currency,
        }
        sent = 0
        for token in profile["tokens"]:
            if await asyncio.to_thread(self._send_to_bound_device, uid, token, title, body, data):
                sent += 1
        return sent

    def notify_new_message_sync(
        self,
        *,
        receiver_id: str,
        sender_name: str,
        listing_title: str,
        conversation_id: str,
        is_offer: bool = False,
        conversation_type: str = "marketplace",
    ) -> str:
        """Send a marketplace message/offer push synchronously.

        Never raises — failures are swallowed and reported via the return
        status so the calling message-send flow is never blocked.
        """
        receiver_id = str(receiver_id or "").strip()
        if not receiver_id:
            return "skipped"
        try:
            profile = self._user_profile(receiver_id)
        except Exception as exc:
            logger.warning("notify_new_message: profile lookup failed: %s", exc)
            return "failed"

        tokens = profile["tokens"]
        if not tokens:
            return "skipped"

        lang = profile["language"]
        sender_name = (sender_name or "User").strip()[:60]
        listing_title = (listing_title or "").strip()[:80]

        if is_offer:
            title = _OFFER_TITLE.get(lang, _OFFER_TITLE["en"])
            body = _OFFER_BODY.get(lang, _OFFER_BODY["en"]).format(
                sender=sender_name, listing=listing_title or "your listing"
            )
            msg_type = "marketplace_offer"
        elif conversation_type == "reel":
            title = _MESSAGE_TITLE.get(lang, _MESSAGE_TITLE["en"])
            body = _REEL_MESSAGE_BODY.get(lang, _REEL_MESSAGE_BODY["en"]).format(
                sender=sender_name
            )
            msg_type = "reel_message"
        elif conversation_type == "direct":
            title = _MESSAGE_TITLE.get(lang, _MESSAGE_TITLE["en"])
            body = _DIRECT_MESSAGE_BODY.get(lang, _DIRECT_MESSAGE_BODY["en"]).format(
                sender=sender_name
            )
            msg_type = "profile_message"
        else:
            title = _MESSAGE_TITLE.get(lang, _MESSAGE_TITLE["en"])
            body = _MESSAGE_BODY.get(lang, _MESSAGE_BODY["en"]).format(
                sender=sender_name, listing=listing_title or "your listing"
            )
            msg_type = "marketplace_message"

        data = {
            "type": msg_type,
            "conversationId": conversation_id,
        }

        sent_any = False
        for token in tokens:
            try:
                if self._send_to_bound_device(receiver_id, token, title, body, data):
                    sent_any = True
            except Exception as exc:
                logger.debug("notify_new_message: send failed: %s", type(exc).__name__)

        status = "sent" if sent_any else "failed"
        logger.info(
            "[OfertixMessages] notify receiver=%s type=%s status=%s",
            receiver_id, msg_type, status,
        )
        return status

    def _send_to_bound_device(
        self, uid: str, token: str, title: str, body: str, data: dict[str, str],
    ) -> bool:
        try:
            if not token_is_bound_to(db, token, uid):
                return False
        except Exception as exc:
            logger.debug("FCM binding lookup failed: %s", type(exc).__name__)
            return False
        return self._send_fcm(token, title, body, {**data, "recipientUid": uid})

    def _user_profile(self, uid: str) -> dict:
        tokens: list[str] = []
        language = "en"
        try:
            doc = db.collection("users").document(uid).get()
            if not doc.exists:
                return {"tokens": tokens, "language": language}
            data = doc.to_dict() or {}

            raw_lang = (
                data.get("language")
                or data.get("preferredLanguage")
                or data.get("locale")
                or "en"
            )
            code = str(raw_lang).strip().lower()[:2]
            language = code if code in _SUPPORTED_LANGS else "en"

            single = data.get("fcmToken")
            if single and isinstance(single, str) and single.strip():
                tokens.append(single.strip())
            for entry in data.get("fcmTokens") or []:
                if entry and isinstance(entry, str) and entry.strip():
                    tokens.append(entry.strip())
        except Exception as exc:
            logger.debug("Could not read user profile: %s", exc)
        return {"tokens": list(dict.fromkeys(tokens)), "language": language}

    def _send_fcm(self, token: str, title: str, body: str, data: dict[str, str]) -> bool:
        try:
            from firebase_admin import messaging

            message = messaging.Message(
                notification=messaging.Notification(title=title, body=body),
                data=data,
                token=token,
            )
            messaging.send(message)
            return True
        except Exception as exc:
            logger.debug("FCM send failed: %s", type(exc).__name__)
            return False


push_notification_service = PushNotificationService()
