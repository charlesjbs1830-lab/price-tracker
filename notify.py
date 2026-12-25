"""Notificações opcionais. Nada acontece se nenhuma variável estiver definida.

DISCORD_WEBHOOK_URL            -> Discord
TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID -> Telegram
"""
import os

from curl_cffi import requests


def send_notification(message: str) -> list[str]:
    """Envia a mensagem pelos canais configurados. Retorna os canais usados."""
    sent = []
    discord = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if discord:
        try:
            requests.post(discord, json={"content": message}, timeout=15)
            sent.append("discord")
        except Exception as e:  # nunca derrubar a coleta
            print(f"[notify] discord falhou: {e}")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if token and chat:
        try:
            requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat, "text": message}, timeout=15)
            sent.append("telegram")
        except Exception as e:
            print(f"[notify] telegram falhou: {e}")
    return sent
