"""
Evolution API v2.x — Python client example.

Covers: instance creation with embedded webhook, QR polling architecture,
sending messages, and parsing inbound webhook events.

Requirements: httpx (async HTTP client)
  pip install httpx
"""

import logging
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

WEBHOOK_EVENTS = ["MESSAGES_UPSERT", "QRCODE_UPDATED", "CONNECTION_UPDATE"]


class EvolutionAPIError(Exception):
    def __init__(self, message: str, status_code: int = 0):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class EvolutionAPIClient:
    """
    Async client for Evolution API v2.x.

    Usage:
        client = EvolutionAPIClient(
            base_url="https://your-evolution-domain.example.com",
            api_key="your-api-key",
            webhook_secret="your-webhook-secret",
        )
        await client.create_instance("my-instance", webhook_url="https://your-backend/webhook")
        await client.connect("my-instance")  # triggers async QR generation
        # Now wait for QRCODE_UPDATED webhook event to receive the QR
    """

    def __init__(self, base_url: str, api_key: str, webhook_secret: str):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.webhook_secret = webhook_secret
        self._headers = {
            "apikey": self.api_key,
            "Content-Type": "application/json",
        }

    # ── Instance management ─────────────────────────────────────────────────

    async def create_instance(
        self,
        instance_name: str,
        webhook_url: Optional[str] = None,
    ) -> dict:
        """
        Create a WhatsApp instance.

        Pass webhook_url to embed the webhook config at creation time — this
        avoids the race condition where QRCODE_UPDATED fires before a separate
        set_webhook call completes.
        """
        payload: dict = {
            "instanceName": instance_name,
            "integration": "WHATSAPP-BAILEYS",
        }
        if webhook_url:
            payload["webhook"] = self._build_webhook_payload(webhook_url)

        try:
            return await self._request("POST", "/instance/create", json=payload)
        except EvolutionAPIError as e:
            if e.status_code in (409, 422):
                logger.warning("Instance %s already exists (status %s)", instance_name, e.status_code)
            raise

    async def connect(self, instance_name: str) -> dict:
        """
        Trigger QR generation for an instance.

        NOTE: In Evolution v2.x this returns {"count": 0} — that is expected.
        The actual QR is delivered asynchronously via the QRCODE_UPDATED webhook event.
        Do NOT try to read the QR from this response.
        """
        return await self._request("GET", f"/instance/connect/{instance_name}")

    async def get_connection_state(self, instance_name: str) -> str:
        """Returns 'open', 'connecting', or 'close'."""
        data = await self._request("GET", f"/instance/connectionState/{instance_name}")
        return data["instance"]["state"]

    async def logout(self, instance_name: str) -> dict:
        """Log out of WhatsApp without deleting the instance. Allows reconnect with new QR."""
        return await self._request("DELETE", f"/instance/logout/{instance_name}")

    async def delete_instance(self, instance_name: str) -> None:
        """Permanently delete a WhatsApp instance. Idempotent — ignores 404."""
        try:
            await self._request("DELETE", f"/instance/delete/{instance_name}")
        except EvolutionAPIError as e:
            if e.status_code == 404:
                logger.warning("delete_instance: %s not found — ignoring", instance_name)
                return
            raise

    # ── Webhook ─────────────────────────────────────────────────────────────

    async def set_webhook(self, instance_name: str, webhook_url: str) -> dict:
        """
        Configure the webhook for an existing instance.

        Use this when the instance already exists. For new instances, prefer
        passing webhook_url to create_instance() instead.

        Common gotcha: wrong field names are silently accepted by Evolution API
        but the webhook won't actually be configured. Always use:
          - "events" (not "byEvents")
          - "webhookBase64" (not "base64")
          - "enabled": true (required)
        """
        return await self._request(
            "POST",
            f"/webhook/set/{instance_name}",
            json={"webhook": self._build_webhook_payload(webhook_url)},
        )

    def _build_webhook_payload(self, webhook_url: str) -> dict:
        return {
            "enabled": True,
            "url": webhook_url,
            "events": WEBHOOK_EVENTS,
            "webhookByEvents": False,
            "webhookBase64": False,
            "headers": {"x-api-key": self.webhook_secret},
        }

    # ── Messaging ────────────────────────────────────────────────────────────

    async def send_text(self, instance_name: str, phone_number: str, text: str) -> dict:
        """
        Send a plain text message.

        phone_number must be in E.164 format WITHOUT the '+' prefix,
        including country code. Examples:
          - Mexico:    5219981234567  (for +52 1 998 123 4567)
          - Argentina: 5491112345678  (for +54 9 11 1234 5678)
          - USA:       12025551234    (for +1 202 555 1234)
        """
        return await self._request(
            "POST",
            f"/message/sendText/{instance_name}",
            json={"number": phone_number, "text": text},
        )

    async def send_buttons(
        self,
        instance_name: str,
        phone_number: str,
        title: str,
        body: str,
        buttons: list[dict],
    ) -> dict:
        """
        Send a message with interactive buttons.

        buttons format: [{"buttonId": "1", "buttonText": {"displayText": "Yes"}}]

        Note: Falls back to plain text on some WhatsApp account types.
        """
        return await self._request(
            "POST",
            f"/message/sendButtons/{instance_name}",
            json={
                "number": phone_number,
                "title": title,
                "description": body,
                "buttons": buttons,
                "footerText": "",
            },
        )

    # ── Webhook event parsing ────────────────────────────────────────────────

    @staticmethod
    def parse_event(payload: dict) -> tuple[str, dict]:
        """
        Parse a raw webhook payload into (event_type, data).

        event_type values:
          - "qrcode.updated"    → QR code ready to display
          - "connection.update" → connection state changed
          - "messages.upsert"   → inbound (or outbound) message received

        Returns lowercase event type and the data dict.
        """
        event_type = payload.get("event", "").lower()
        data = payload.get("data", {})
        return event_type, data

    @staticmethod
    def extract_qr(data: dict) -> Optional[str]:
        """
        Extract the QR code base64 string from a QRCODE_UPDATED event data dict.

        Returns a full data URI: "data:image/png;base64,..."
        Use directly as the src of an <img> element.
        """
        return data.get("qrcode", {}).get("base64")

    @staticmethod
    def extract_connection_state(data: dict) -> Optional[str]:
        """
        Extract the connection state from a CONNECTION_UPDATE event data dict.

        Returns "open", "connecting", or "close".
        """
        return data.get("instance", {}).get("state")

    @staticmethod
    def extract_inbound_messages(data: dict) -> list[dict]:
        """
        Extract inbound (not sent by us) messages from a MESSAGES_UPSERT event.

        Each returned dict has:
          - "sender": JID string, e.g. "521XXXXXXXXXX@s.whatsapp.net"
          - "body":   plain text content of the message
        """
        results = []
        for msg in data.get("messages", []):
            if msg.get("key", {}).get("fromMe"):
                continue
            sender = msg.get("key", {}).get("remoteJid", "")
            body = (
                msg.get("message", {}).get("conversation")
                or msg.get("message", {}).get("extendedTextMessage", {}).get("text")
                or ""
            )
            results.append({"sender": sender, "body": body})
        return results

    # ── Internal ─────────────────────────────────────────────────────────────

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.request(
                method,
                f"{self.base_url}{path}",
                headers=self._headers,
                **kwargs,
            )
            if not response.is_success:
                raise EvolutionAPIError(
                    message=f"Evolution API error {response.status_code}: {response.text[:300]}",
                    status_code=response.status_code,
                )
            return response.json()


# ── FastAPI webhook handler example ─────────────────────────────────────────

"""
Example FastAPI endpoint that receives Evolution API webhook events:

from fastapi import APIRouter, Request, Header, HTTPException

router = APIRouter()
client = EvolutionAPIClient(...)

@router.post("/webhooks/whatsapp")
async def whatsapp_webhook(
    request: Request,
    x_api_key: str = Header(None),
):
    # Always return 200 — Evolution retries on non-200 responses
    if x_api_key != "your-webhook-secret":
        return {"status": "unauthorized"}  # still 200

    payload = await request.json()
    event_type, data = EvolutionAPIClient.parse_event(payload)

    if event_type == "qrcode.updated":
        qr = EvolutionAPIClient.extract_qr(data)
        if qr:
            # Save to DB so frontend can poll it
            await save_qr_to_db(qr)

    elif event_type == "connection.update":
        state = EvolutionAPIClient.extract_connection_state(data)
        if state == "open":
            await mark_device_connected()
            await clear_qr_from_db()
        elif state == "close":
            await mark_device_disconnected()

    elif event_type == "messages.upsert":
        messages = EvolutionAPIClient.extract_inbound_messages(data)
        for msg in messages:
            await handle_inbound_message(msg["sender"], msg["body"])

    return {"status": "ok"}
"""
