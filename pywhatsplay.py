"""Lightweight WhatsApp Web automation library built on Playwright.

Uses WhatsApp Web's internal ``WAWebCollections`` via ``page.evaluate`` for
fast, in-memory reads of contacts and groups, and sends messages via internal
actions with an automatic UI fallback if internal send APIs change.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import json
from pathlib import Path
import re
import shutil
import sys
import time
from typing import Any, Iterator
from urllib.parse import quote
import os

from playwright.sync_api import BrowserContext, Page, Playwright, sync_playwright

USER_DATA_DIR = "whatsapp_profile"


def get_default_user_data_dir() -> str:
    """Return '<entry_script_dir>/whatsapp_profile', or '<cwd>/whatsapp_profile' in interactive mode."""
    entry = sys.argv[0] if sys.argv else ""
    if entry and entry not in ("-c", "-m"):
        entry_path = Path(entry)
        if entry_path.exists():
            return str(entry_path.resolve().parent / USER_DATA_DIR)
    return str(Path.cwd() / USER_DATA_DIR)

FIREFOX_PREFS = {
    "dom.storageManager.prompt.testing": True,
    "dom.storageManager.prompt.testing.allow": True,
}

_REQUIRE_COLLECTIONS_JS = """
() => {
    if (typeof window.require !== 'function') {
        throw new Error('WhatsApp Web is not loaded yet (window.require unavailable).');
    }
    const collections = window.require('WAWebCollections');
    if (!collections || !collections.Contact || !collections.Chat) {
        throw new Error('WAWebCollections is not ready yet.');
    }
    return collections;
}
"""

_SERIALIZE_CONTACT_JS = """
(c, chat = null) => {
    let getters = null;
    try { getters = window.require('WAWebContactGetters'); } catch {}
    const jid = c.id?._serialized || null;
    const server = c.id?.server || null;
    const number = c.phoneNumber?.user || (server === 'c.us' ? c.id?.user : null);
    const isMyContact = getters?.getIsMyContact
        ? getters.getIsMyContact(c)
        : (c.isMyContact ?? c.isAddressBookContact ?? Boolean(c.name));
    const verifiedName = c.verifiedName || getters?.getVerifiedName?.(c) || null;
    const rawPushname = getters?.getPushname?.(c) || c.pushname || null;
    const isBusiness = (getters?.getIsBusiness ? getters.getIsBusiness(c) : c.isBusiness) || Boolean(verifiedName);
    const isBlocked = getters?.getIsBlocked ? getters.getIsBlocked(c) : c.isBlocked;
    const chatTitle = chat?.formattedTitle || chat?.name || null;
    const looksLikePhone = chatTitle && number && chatTitle.replace(/\\D/g, '') === number;
    const fallbackTitle = (!looksLikePhone && chatTitle && chatTitle !== c.name) ? chatTitle : null;
    let msgNotifyName = null;
    if (!rawPushname && !verifiedName && !fallbackTitle && chat?.msgs?.getModelsArray) {
        const msgs = chat.msgs.getModelsArray();
        for (let i = msgs.length - 1; i >= 0; i--) {
            const m = msgs[i];
            if (!m?.id?.fromMe && m?.notifyName) {
                msgNotifyName = m.notifyName;
                break;
            }
        }
    }
    return {
        id: jid,
        jid: jid,
        lid: server === 'lid' ? jid : null,
        number: number || null,
        name: c.name || null,
        pushname: rawPushname || verifiedName || fallbackTitle || msgNotifyName || null,
        verified_name: verifiedName,
        short_name: c.shortName || null,
        is_my_contact: Boolean(isMyContact),
        is_business: Boolean(isBusiness),
        is_blocked: Boolean(isBlocked),
    };
}
"""

_IS_USER_CONTACT_JS = """
(c) => {
    if (!c || !c.id) return false;
    const server = c.id.server;
    const serialized = c.id._serialized || '';
    if (serialized === 'status@broadcast') return false;
    if (c.isGroup === true || server === 'g.us' || server === 'broadcast' || server === 'newsletter') {
        return false;
    }
    return c.isUser === true || server === 'c.us' || server === 'lid';
}
"""

_SERIALIZE_GROUP_JS = """
(chat, includeParticipants) => {
    const meta = chat.groupMetadata || null;
    const rawParticipants = meta?.participants?.getModelsArray
        ? meta.participants.getModelsArray()
        : [];
    const data = {
        id: chat.id?._serialized || null,
        jid: chat.id?._serialized || null,
        number: chat.id?.user || null,
        name: chat.name || chat.formattedTitle || meta?.subject || null,
        description: meta?.desc || null,
        owner: meta?.owner?._serialized || null,
        creation: meta?.creation || null,
        participants_count: rawParticipants.length || meta?.size || 0,
    };
    if (includeParticipants) {
        data.participants = rawParticipants.map((p) => ({
            id: p.id?._serialized || null,
            number: p.id?.user || null,
            is_admin: Boolean(p.isAdmin),
            is_super_admin: Boolean(p.isSuperAdmin),
        }));
    }
    return data;
}
"""


_SERIALIZE_MSG_JS = """
(m, chat, Contact) => {
    const typeMap = {
        chat: 'text',
        ptt: 'audio',
        audio: 'audio',
        image: 'image',
        video: 'video',
        sticker: 'sticker',
        document: 'document',
        location: 'location',
        vcard: 'contact',
        multi_vcard: 'contact',
        poll_creation: 'poll',
        revoked: 'deleted',
    };
    const msgType = typeMap[m.type] || m.type || 'unknown';
    const isGroup = Boolean(chat.isGroup || chat.id?.server === 'g.us');
    const senderJid = isGroup
        ? (m.author?._serialized || m.senderObj?.id?._serialized || null)
        : (chat.id?._serialized || null);
    const senderContact = senderJid ? Contact.get(senderJid) : null;
    const senderNumber = senderContact?.phoneNumber?.user
        || (senderJid?.endsWith('@c.us') ? senderJid.split('@')[0] : null);
    const senderName = m.notifyName
        || senderContact?.name
        || senderContact?.pushname
        || chat.name
        || chat.formattedTitle
        || null;

    return {
        id: m.id?._serialized || null,
        chat_id: chat.id?._serialized || null,
        chat_name: chat.name || chat.formattedTitle || chat.groupMetadata?.subject || null,
        is_group: isGroup,
        sender_id: senderJid,
        sender_number: senderNumber,
        sender_name: senderName,
        type: msgType,
        content: msgType === 'text' ? (m.body || '') : null,
        timestamp: m.t || null,
    };
}
"""

_EXTRACT_CHAT_MSGS_JS = """
(chat, Contact, serializeMsg, onlyUnread, limit) => {
    const ignoredTypes = new Set(['e2e_notification', 'gp2', 'notification_template', 'protocol']);
    const msgs = chat.msgs?.getModelsArray ? chat.msgs.getModelsArray() : [];
    const incoming = msgs.filter(
        (m) => m && !m.id?.fromMe && !ignoredTypes.has(m.type)
    );
    if (onlyUnread) {
        const unread = Number(chat.unreadCount || 0);
        if (unread <= 0) return [];
        const sliceCount = Math.min(unread, limit);
        return incoming.slice(-sliceCount).map((m) => serializeMsg(m, chat, Contact));
    }
    return incoming.slice(-limit).map((m) => serializeMsg(m, chat, Contact));
}
"""


def _attach_formatted_datetime(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Populate local date, time, and sent_at fields from unix timestamps."""
    for msg in messages:
        ts = msg.get("timestamp")
        if ts:
            dt = datetime.fromtimestamp(ts)
            msg["date"] = dt.strftime("%Y-%m-%d")
            msg["time"] = dt.strftime("%H:%M:%S")
            msg["sent_at"] = dt.strftime("%Y-%m-%d %H:%M:%S")
        else:
            msg["date"] = None
            msg["time"] = None
            msg["sent_at"] = None
    return messages


def normalize_jid(identifier: str, *, is_group: bool = False) -> str:
    """Normalize a phone number or JID into a WhatsApp JID string."""
    cleaned = identifier.strip()
    if "@" in cleaned:
        return cleaned
    digits = re.sub(r"\D", "", cleaned)
    if not digits:
        raise ValueError(f"Invalid WhatsApp identifier: {identifier!r}")
    suffix = "@g.us" if is_group else "@c.us"
    return f"{digits}{suffix}"


def launch_firefox_context(
    playwright: Playwright,
    user_data_dir: str | None = None,
    headless: bool = False, # False = Firefox window not apper
) -> BrowserContext:
    """Launch a persistent Firefox context with persistent storage auto-approved."""
    resolved_dir = user_data_dir or get_default_user_data_dir()
    return playwright.firefox.launch_persistent_context(
        user_data_dir=resolved_dir,
        headless=headless,
        slow_mo=500,
        firefox_user_prefs=FIREFOX_PREFS,
    )


def _wait_for_whatsapp_login(page: Page) -> None:
    """Wait until the WhatsApp Web loading bar finishes and the main UI is visible."""
    while True:
        time.sleep(2)
        try:
            if not page.get_by_role("progressbar").is_visible():
                break
        except Exception:
            pass

    while True:
        time.sleep(2)
        try:
            if page.get_by_role("button", name="Menu").is_visible(timeout=3000):
                break
        except Exception:
            pass


def login_by_QR_code(user_data_dir: str | None = None) -> None:
    """Open WhatsApp Web in a visible browser so the user can scan the QR code and save the session."""
    resolved_dir = user_data_dir or get_default_user_data_dir()
    with sync_playwright() as playwright:
        context = launch_firefox_context(playwright, user_data_dir=resolved_dir, headless=False)
        page = context.pages[0] if context.pages else context.new_page()
        page.goto("https://web.whatsapp.com/login/")

        count = 0
        while True:
            time.sleep(1)
            try:
                if page.get_by_role("button", name="Menu").is_visible():
                    print("You already logged")
                    context.close()
                    return
            except:
                pass
            count += 1
            if count >= 5:
                print('You are not Logged, please scan QR-Code to login')
                # Close browser before deleting the profile directory, then reopen clean for QR login
                context.close()
                shutil.rmtree(resolved_dir, ignore_errors=True)
                context = launch_firefox_context(playwright, user_data_dir=resolved_dir, headless=False)
                page = context.pages[0] if context.pages else context.new_page()
                page.goto("https://web.whatsapp.com/login/")
                break

        while True:
            time.sleep(2)
            try:
                if not page.get_by_role("img", name="Scan this QR code to link a").is_visible(timeout=3000):
                    break
            except:
                pass

        print('Logging...')
        while True:
            time.sleep(2)
            try:
                if not page.get_by_role("progressbar").is_visible():
                    break
            except:
                pass

        if page.get_by_role("button", name="Close").is_visible(timeout=7000):
            page.get_by_role("button", name="Close").click()

        _wait_for_whatsapp_login(page)
        print("Session saved")
        context.close()


class WhatsAppClient:
    """High-level client for interacting with an authenticated WhatsApp Web page."""

    def __init__(self, page: Page) -> None:
        self.page = page
        self._seen_msg_ids: set[str] = set()

    @classmethod
    @contextmanager
    def connect(
        cls,
        user_data_dir: str | None = None,
        *,
        headless: bool = True,
    ) -> Iterator[WhatsAppClient]:
        """Context manager that opens an authenticated WhatsApp Web session and closes it on exit."""
        with sync_playwright() as playwright:
            context = launch_firefox_context(
                playwright,
                user_data_dir=user_data_dir,
                headless=headless,
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto("https://web.whatsapp.com/")
                _wait_for_whatsapp_login(page)
                client = cls(page)
                client.wait_until_ready()
                yield client
            finally:
                context.close()

    def wait_until_ready(self, timeout_ms: int = 30000) -> None:
        """Wait until WhatsApp Web internal collections are initialized."""
        self.page.wait_for_function(
            """() => {
                try {
                    const c = window.require && window.require('WAWebCollections');
                    return Boolean(c && c.Contact && c.Chat);
                } catch {
                    return false;
                }
            }""",
            timeout=timeout_ms,
        )

    def list_contacts(self, *, only_my_contacts: bool = False) -> list[dict[str, Any]]:
        """Return deduplicated contacts from your conversations (saved and unsaved).

        Args:
            only_my_contacts: Keep only contacts saved in your address book.
        """
        return self.page.evaluate(
            f"""(onlyMyContacts) => {{
                const {{ Contact, Chat }} = ({_REQUIRE_COLLECTIONS_JS})();
                const serialize = {_SERIALIZE_CONTACT_JS};
                const isUserContact = {_IS_USER_CONTACT_JS};

                const byKey = new Map();
                const upsert = (item) => {{
                    if (!item || !item.jid) return;
                    if (onlyMyContacts && !item.is_my_contact) return;
                    const key = item.number || item.jid;
                    const existing = byKey.get(key);
                    if (!existing) {{
                        byKey.set(key, item);
                        return;
                    }}
                    const preferNewId = existing.id?.endsWith('@lid') && item.id?.endsWith('@c.us');
                    byKey.set(key, {{
                        id: preferNewId ? item.id : existing.id,
                        jid: preferNewId ? item.jid : existing.jid,
                        lid: existing.lid || item.lid || null,
                        number: existing.number || item.number || null,
                        name: existing.name || item.name || null,
                        pushname: existing.pushname || item.pushname || null,
                        verified_name: existing.verified_name || item.verified_name || null,
                        short_name: existing.short_name || item.short_name || null,
                        is_my_contact: existing.is_my_contact || item.is_my_contact,
                        is_business: existing.is_business || item.is_business,
                        is_blocked: existing.is_blocked || item.is_blocked,
                    }});
                }};

                for (const chat of Chat.getModelsArray()) {{
                    if (!isUserContact(chat)) continue;
                    const jid = chat.id?._serialized;
                    if (!jid) continue;
                    const contact = chat.contact || Contact.get(jid);
                    if (contact) {{
                        const item = serialize(contact, chat);
                        upsert(item);
                        if (item.number && !jid.endsWith('@c.us')) {{
                            const phoneContact = Contact.get(`${{item.number}}@c.us`);
                            if (phoneContact) upsert(serialize(phoneContact, chat));
                        }}
                    }} else {{
                        const server = chat.id?.server || null;
                        upsert({{
                            id: jid,
                            jid: jid,
                            lid: server === 'lid' ? jid : null,
                            number: server === 'c.us' ? (chat.id?.user || null) : null,
                            name: chat.name || chat.formattedTitle || null,
                            pushname: null,
                            verified_name: null,
                            short_name: null,
                            is_my_contact: Boolean(chat.name),
                            is_business: false,
                            is_blocked: false,
                        }});
                    }}
                }}

                return Array.from(byKey.values());
            }}""",
            only_my_contacts,
        )

    def list_groups(
        self,
        *,
        include_participants: bool = False,
        sync_metadata: bool = True,
    ) -> list[dict[str, Any]]:
        """Return all groups with id, jid, number, name, and participant count."""
        return self.page.evaluate(
            f"""async ({{ includeParticipants, syncMetadata }}) => {{
                const {{ Chat, GroupMetadata }} = ({_REQUIRE_COLLECTIONS_JS})();
                const serialize = {_SERIALIZE_GROUP_JS};
                const groups = Chat.getModelsArray()
                    .filter((chat) => chat.isGroup || chat.id?.server === 'g.us');

                if (syncMetadata && GroupMetadata?.update) {{
                    const missing = groups.filter((chat) => {{
                        const count = chat.groupMetadata?.participants?.getModelsArray?.().length || 0;
                        return !chat.groupMetadata || count === 0;
                    }});
                    await Promise.allSettled(missing.map((chat) => GroupMetadata.update(chat.id)));
                }}

                return groups.map((chat) => serialize(chat, includeParticipants));
            }}""",
            {"includeParticipants": include_participants, "syncMetadata": sync_metadata},
        )

    def get_contact(self, identifier: str) -> dict[str, Any] | None:
        """Fetch details for a single contact by JID or phone number."""
        jid = normalize_jid(identifier, is_group=False)
        digits = jid.split("@", 1)[0]
        return self.page.evaluate(
            f"""({{ jid, digits }}) => {{
                const {{ Contact }} = ({_REQUIRE_COLLECTIONS_JS})();
                const serialize = {_SERIALIZE_CONTACT_JS};
                const isUserContact = {_IS_USER_CONTACT_JS};
                const contact = Contact.get(jid) || Contact.getModelsArray().find(
                    (c) => isUserContact(c) && (
                        c.id?._serialized === jid
                        || c.id?.user === digits
                        || c.phoneNumber?.user === digits
                    )
                );
                return contact ? serialize(contact) : null;
            }}""",
            {"jid": jid, "digits": digits},
        )

    def get_group(self, identifier: str) -> dict[str, Any] | None:
        """Fetch full details for a group by ID/JID or group number."""
        jid = normalize_jid(identifier, is_group=True)
        digits = jid.split("@", 1)[0]
        return self.page.evaluate(
            f"""async ({{ jid, digits }}) => {{
                const {{ Chat, GroupMetadata }} = ({_REQUIRE_COLLECTIONS_JS})();
                const serialize = {_SERIALIZE_GROUP_JS};
                const chat = Chat.get(jid) || Chat.getModelsArray().find(
                    (c) => (c.isGroup || c.id?.server === 'g.us')
                        && (c.id?._serialized === jid || c.id?.user === digits)
                );
                if (!chat) return null;
                if (!chat.groupMetadata && GroupMetadata?.update) {{
                    try {{ await GroupMetadata.update(chat.id); }} catch {{}}
                }}
                return serialize(chat, true);
            }}""",
            {"jid": jid, "digits": digits},
        )

    def send_message_to_contact(self, phone_number: str, message: str) -> dict[str, Any]:
        """Send a text message to a contact using only their phone number."""
        if "@" in phone_number:
            raise ValueError("Pass only the phone number (e.g. '5511999999999'), not a JID/@lid.")
        jid = normalize_jid(phone_number, is_group=False)
        return self._send_to_jid(jid, message, is_group=False)

    def send_message_to_group(self, identifier: str, message: str) -> dict[str, Any]:
        """Send a text message to a group identified by JID or group number."""
        jid = normalize_jid(identifier, is_group=True)
        return self._send_to_jid(jid, message, is_group=True)

    def _send_to_jid(self, jid: str, message: str, *, is_group: bool) -> dict[str, Any]:
        """Try sending via internal WhatsApp Web JS actions; fall back to UI if needed."""
        js_result = self.page.evaluate(
            f"""async ({{ jid, message }}) => {{
                try {{
                    const {{ Chat, Contact }} = ({_REQUIRE_COLLECTIONS_JS})();
                    let chat = Chat.get(jid);
                    if (!chat && jid.endsWith('@lid')) {{
                        const contact = Contact.get(jid);
                        const phoneJid = contact?.phoneNumber?._serialized;
                        if (phoneJid) chat = Chat.get(phoneJid);
                    }}
                    if (!chat) {{
                        const WidFactory = window.require('WAWebWidFactory');
                        const FindChat = window.require('WAWebFindChatAction');
                        if (WidFactory?.createWid && FindChat?.findOrCreateLatestChat) {{
                            const wid = WidFactory.createWid(jid);
                            const found = await FindChat.findOrCreateLatestChat(wid);
                            chat = found?.chat || found || null;
                        }}
                    }}
                    if (!chat) {{
                        return {{ ok: false, reason: 'chat_not_found' }};
                    }}

                    const SendMsg = window.require('WAWebSendMsgChatAction');
                    if (typeof SendMsg?.sendTextMsgToChat === 'function') {{
                        await SendMsg.sendTextMsgToChat(chat, message);
                        return {{ ok: true, method: 'internal_js', to: chat.id?._serialized || jid }};
                    }}
                    return {{ ok: false, reason: 'send_fn_unavailable' }};
                }} catch (err) {{
                    return {{ ok: false, reason: String(err) }};
                }}
            }}""",
            {"jid": jid, "message": message},
        )
        if js_result.get("ok"):
            return js_result

        return self._send_via_ui_fallback(
            jid,
            message,
            is_group=is_group,
            js_reason=js_result.get("reason"),
        )

    def _send_via_ui_fallback(
        self,
        jid: str,
        message: str,
        *,
        is_group: bool,
        js_reason: str | None = None,
    ) -> dict[str, Any]:
        """Fallback sender using internal chat opener, search UI, or phone URL."""
        resolved = self.page.evaluate(
            f"""async (jid) => {{
                try {{
                    const {{ Chat, Contact }} = ({_REQUIRE_COLLECTIONS_JS})();
                    const Cmd = window.require('WAWebCmd')?.Cmd;
                    let chat = Chat.get(jid);
                    let phone = jid.endsWith('@c.us') ? jid.split('@')[0] : null;
                    if (!chat && jid.endsWith('@lid')) {{
                        const contact = Contact.get(jid);
                        phone = contact?.phoneNumber?.user || null;
                        if (phone) chat = Chat.get(`${{phone}}@c.us`);
                    }}
                    const groupName = chat?.name || chat?.formattedTitle || chat?.groupMetadata?.subject || null;
                    let cmdError = null;
                    if (chat && Cmd) {{
                        for (const fn of [
                            () => Cmd.openChatBottom?.({{ chat }}),
                            () => Cmd.openChatBottom?.(chat),
                            () => Cmd.openChatAt?.({{ chat }}),
                        ]) {{
                            try {{
                                const res = await fn();
                                if (res !== undefined) {{
                                    return {{ opened: true, phone, groupName }};
                                }}
                            }} catch (err) {{
                                cmdError = String(err);
                            }}
                        }}
                    }}
                    return {{ opened: false, phone, groupName, cmdError }};
                }} catch (err) {{
                    return {{ opened: false, phone: null, groupName: null, cmdError: String(err) }};
                }}
            }}""",
            jid,
        )

        if resolved.get("opened"):
            textbox = self.page.locator("footer div[contenteditable='true']").last
            textbox.wait_for(state="visible", timeout=10000)
            textbox.click()
            textbox.fill(message)
            textbox.press("Enter")
            return {"ok": True, "method": "ui_fallback_cmd", "to": jid}

        group_name = resolved.get("groupName")
        if is_group and group_name:
            search_box = self.page.locator("div[contenteditable='true'][data-tab='3']").first
            search_box.wait_for(state="visible", timeout=10000)
            search_box.click()
            search_box.fill(group_name)
            group_item = self.page.locator(f"span[title={json.dumps(group_name)}]").first
            group_item.wait_for(state="visible", timeout=10000)
            group_item.click()

            textbox = self.page.locator("footer div[contenteditable='true']").last
            textbox.wait_for(state="visible", timeout=10000)
            textbox.click()
            textbox.fill(message)
            textbox.press("Enter")
            return {"ok": True, "method": "ui_fallback_search", "to": jid}

        phone = resolved.get("phone")
        if not is_group and phone:
            url = f"https://web.whatsapp.com/send?phone={phone}&text={quote(message)}"
            self.page.goto(url, wait_until="load")
            textbox = self.page.locator("footer div[contenteditable='true']").last
            textbox.wait_for(state="visible", timeout=20000)
            textbox.press("Enter")
            return {"ok": True, "method": "ui_fallback_url", "to": jid}

        raise RuntimeError(
            f"Could not open chat {jid} for UI fallback send "
            f"(js_reason={js_reason!r}, cmd_error={resolved.get('cmdError')!r})."
        )

    def _filter_new_messages(
        self,
        messages: list[dict[str, Any]],
        *,
        only_new: bool,
    ) -> list[dict[str, Any]]:
        if not only_new:
            return messages
        fresh: list[dict[str, Any]] = []
        for msg in messages:
            msg_id = msg.get("id")
            if msg_id and msg_id in self._seen_msg_ids:
                continue
            if msg_id:
                self._seen_msg_ids.add(msg_id)
            fresh.append(msg)
        return fresh

    def get_received_messages(
        self,
        *,
        only_unread: bool = True,
        only_new: bool = True,
        limit_per_chat: int = 20,
    ) -> list[dict[str, Any]]:
        """Read received messages from any contact or group (defaults to unread and unseen)."""
        messages = self.page.evaluate(
            f"""({{ onlyUnread, limitPerChat }}) => {{
                const {{ Chat, Contact }} = ({_REQUIRE_COLLECTIONS_JS})();
                const serializeMsg = {_SERIALIZE_MSG_JS};
                const extractMsgs = {_EXTRACT_CHAT_MSGS_JS};
                const results = [];
                for (const chat of Chat.getModelsArray()) {{
                    const id = chat.id?._serialized || '';
                    const server = chat.id?.server;
                    if (id === 'status@broadcast' || server === 'broadcast' || server === 'newsletter') {{
                        continue;
                    }}
                    results.push(...extractMsgs(chat, Contact, serializeMsg, onlyUnread, limitPerChat));
                }}
                results.sort((a, b) => (a.timestamp || 0) - (b.timestamp || 0));
                return results;
            }}""",
            {"onlyUnread": only_unread, "limitPerChat": limit_per_chat},
        )
        return self._filter_new_messages(_attach_formatted_datetime(messages), only_new=only_new)

    def get_messages_from_contact(
        self,
        phone_number: str,
        *,
        only_unread: bool = True,
        only_new: bool = True,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Read received messages from a specific contact by phone number."""
        if "@" in phone_number:
            raise ValueError("Pass only the phone number (e.g. '5511999999999'), not a JID/@lid.")
        jid = normalize_jid(phone_number, is_group=False)
        digits = jid.split("@", 1)[0]
        messages = self.page.evaluate(
            f"""({{ jid, digits, onlyUnread, limit }}) => {{
                const {{ Chat, Contact }} = ({_REQUIRE_COLLECTIONS_JS})();
                const serializeMsg = {_SERIALIZE_MSG_JS};
                const extractMsgs = {_EXTRACT_CHAT_MSGS_JS};
                let chat = Chat.get(jid);
                if (!chat) {{
                    chat = Chat.getModelsArray().find((c) => {{
                        if (c.isGroup || c.id?.server === 'g.us') return false;
                        if (c.id?.user === digits) return true;
                        const contact = c.contact || Contact.get(c.id?._serialized);
                        return contact?.phoneNumber?.user === digits;
                    }}) || null;
                }}
                if (!chat) return [];
                return extractMsgs(chat, Contact, serializeMsg, onlyUnread, limit);
            }}""",
            {"jid": jid, "digits": digits, "onlyUnread": only_unread, "limit": limit},
        )
        return self._filter_new_messages(_attach_formatted_datetime(messages), only_new=only_new)

    def get_messages_from_group(
        self,
        identifier: str,
        *,
        only_unread: bool = True,
        only_new: bool = True,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Read received messages from a specific group by JID or group number."""
        jid = normalize_jid(identifier, is_group=True)
        digits = jid.split("@", 1)[0]
        messages = self.page.evaluate(
            f"""({{ jid, digits, onlyUnread, limit }}) => {{
                const {{ Chat, Contact }} = ({_REQUIRE_COLLECTIONS_JS})();
                const serializeMsg = {_SERIALIZE_MSG_JS};
                const extractMsgs = {_EXTRACT_CHAT_MSGS_JS};
                const chat = Chat.get(jid) || Chat.getModelsArray().find(
                    (c) => (c.isGroup || c.id?.server === 'g.us')
                        && (c.id?._serialized === jid || c.id?.user === digits)
                );
                if (!chat) return [];
                return extractMsgs(chat, Contact, serializeMsg, onlyUnread, limit);
            }}""",
            {"jid": jid, "digits": digits, "onlyUnread": only_unread, "limit": limit},
        )
        return self._filter_new_messages(_attach_formatted_datetime(messages), only_new=only_new)

    def mark_as_read(self, identifier: str) -> bool:
        """Mark a contact or group chat as read (clears unreadCount and sends read receipt).

        Args:
            identifier: Contact phone number, contact JID, or group JID (@g.us).
        """
        is_group = identifier.strip().endswith("@g.us")
        jid = normalize_jid(identifier, is_group=is_group)
        digits = jid.split("@", 1)[0]
        return self.page.evaluate(
            f"""async ({{ jid, digits, isGroup }}) => {{
                const {{ Chat, Contact }} = ({_REQUIRE_COLLECTIONS_JS})();
                let chat = Chat.get(jid);
                if (!chat && !isGroup) {{
                    chat = Chat.getModelsArray().find((c) => {{
                        if (c.isGroup || c.id?.server === 'g.us') return false;
                        if (c.id?.user === digits) return true;
                        const contact = c.contact || Contact.get(c.id?._serialized);
                        return contact?.phoneNumber?.user === digits;
                    }}) || null;
                }}
                if (!chat) return false;

                for (const modName of ['WAWebUpdateUnreadChatAction', 'WAWebSendSeenChatAction']) {{
                    try {{
                        const mod = window.require(modName);
                        if (typeof mod?.sendSeen === 'function') {{
                            await mod.sendSeen(chat);
                            return true;
                        }}
                    }} catch {{}}
                }}

                try {{
                    const Cmd = window.require('WAWebCmd')?.Cmd;
                    if (typeof Cmd?.sendSeen === 'function') {{
                        await Cmd.sendSeen(chat);
                        return true;
                    }}
                }} catch {{}}

                return false;
            }}""",
            {"jid": jid, "digits": digits, "isGroup": is_group},
        )
