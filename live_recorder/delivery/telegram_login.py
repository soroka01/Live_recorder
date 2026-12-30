"""First-run sign-in (plain console, before the dashboard takes over the terminal)."""
from __future__ import annotations

import asyncio
import contextlib
import getpass
import io
from collections.abc import Callable
from datetime import datetime, timezone

from telethon import TelegramClient, errors

from ..i18n import tr
from ..i18n.reasons import reason_of
from .telegram_credentials import TelegramUserSettings
from .telegram_types import display_name, new_client


async def _qr_login(client: TelegramClient, say: Callable[[str], None], attempts: int) -> None:
    import qrcode

    for attempt in range(1, attempts + 1):
        qr = await client.qr_login()
        timeout = max(0.0, (qr.expires - datetime.now(timezone.utc)).total_seconds())
        waiting = asyncio.create_task(qr.wait(timeout=timeout))
        try:
            await asyncio.sleep(0)  # let Telethon register its login handler before the code is shown
            code = qrcode.QRCode(border=2)
            code.add_data(qr.url)
            code.make(fit=True)
            buffer = io.StringIO()
            code.print_ascii(out=buffer, invert=True)
            say("")
            say(tr("Telegram sign-in: Settings → Devices → Link Desktop Device."))
            say(tr("Scan the QR code (Ctrl+C skips the sign-in). Fallback link:"))
            say(qr.url)
            say("")
            for row in buffer.getvalue().splitlines():
                say(row)
            await waiting
            client.session.save()
            return
        except (asyncio.TimeoutError, TimeoutError):
            say(tr("The QR code has expired, making a new one ({attempt}/{attempts}).", attempt=attempt, attempts=attempts))
        except errors.SessionPasswordNeededError:
            password = await asyncio.to_thread(getpass.getpass, tr("Telegram cloud password (input is hidden): "))
            await client.sign_in(password=password)
            client.session.save()
            return
        except errors.FloodWaitError as exc:
            raise RuntimeError(tr("Telegram is limiting sign-in attempts. Wait {seconds} s.", seconds=exc.seconds)) from exc
        finally:
            if not waiting.done():
                waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
    raise RuntimeError(tr("The QR code has expired, no attempts left."))


async def _preflight(user_settings: TelegramUserSettings, say: Callable[[str], None], attempts: int) -> str:
    client = new_client(user_settings, connection_retries=1, receive_updates=True)
    try:
        await asyncio.wait_for(client.connect(), 20)
        if not await asyncio.wait_for(client.is_user_authorized(), 20):
            if attempts <= 0:
                raise RuntimeError(tr("the session is not authorized; start the program in a plain console and scan the QR code"))
            await _qr_login(client, say, attempts)
        me = await asyncio.wait_for(client.get_me(), 20)
        return display_name(me)
    finally:
        with contextlib.suppress(Exception):
            await client.disconnect()


def sign_in_if_needed(
    user_settings: TelegramUserSettings,
    say: Callable[[str], None] = print,
    *,
    attempts: int = 10,
) -> tuple[bool, str]:
    """Make sure the session is authorized. Returns (signed_in, message); never raises for network or skipped sign-in."""
    try:
        name = asyncio.run(_preflight(user_settings, say, attempts))
    except KeyboardInterrupt:
        return False, tr("Telegram sign-in skipped")
    except (OSError, ConnectionError, asyncio.TimeoutError, TimeoutError) as exc:
        return False, tr("no connection to Telegram ({error}); will connect later", error=type(exc).__name__)
    except Exception as exc:
        return False, tr("Telegram sign-in failed: {reason}", reason=reason_of(exc))
    return True, name
