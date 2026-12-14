# pywhatsplay

A lightweight, fast Python library for automating **WhatsApp Web** using **Playwright** (Firefox persistent context).

- **Fast in-memory reads** via WhatsApp Web's internal `WAWebCollections` (contacts, groups, messages) instead of slow DOM scraping.
- **Automatic session persistence** using a Firefox profile directory (`whatsapp_profile/`).
- **Reliable message sending** using internal JS actions with an automatic UI fallback.
- **Simple dictionary outputs** ready for bots, APIs, and AI/LLM tool-calling.

---

## Installation

```bash
pip install pywhatsplay
playwright install firefox
```

Or from source:

```bash
git clone https://github.com/YOUR_USERNAME/YOUR_REPO.git
cd YOUR_REPO
pip install -r requirements.txt
playwright install firefox
```

---

## Quick Start

### 1. First-time QR Code Login

Run `login_by_QR_code()` once to open a visible browser window, scan the QR code with your phone, and save your session to `whatsapp_profile/`:

```python
from pywhatsplay import login_by_QR_code

login_by_QR_code()
```

### 2. Connect Using the Saved Session

```python
from pywhatsplay import WhatsAppClient

with WhatsAppClient.connect(headless=True) as wa:
    contacts = wa.list_contacts()
    groups = wa.list_groups()
    print(f"Loaded {len(contacts)} contacts and {len(groups)} groups")
```

---

## Usage Examples

### Contacts & Groups

```python
with WhatsAppClient.connect(headless=True) as wa:
    # List all contacts from your conversations (saved + unsaved, deduplicated)
    contacts = wa.list_contacts()

    # List only contacts saved in your phonebook
    saved_contacts = wa.list_contacts(only_my_contacts=True)

    # List all groups (with participant count)
    groups = wa.list_groups()

    # Get details for a specific contact (accepts phone number or JID)
    contact = wa.get_contact("5511978220021")

    # Get details for a specific group (includes participant list)
    group = wa.get_group("120363236315936742@g.us")
```

### Sending Messages

```python
with WhatsAppClient.connect(headless=True) as wa:
    # To a contact: pass the phone number (without '@')
    wa.send_message_to_contact("5511978220021", "Hello from Python!")

    # To a group: pass the group JID (@g.us) or group number
    wa.send_message_to_group("120363236315936742@g.us", "Hello group!")
```

### Reading & Monitoring Messages

Each returned message is a dictionary with:
`id`, `chat_id`, `chat_name`, `is_group`, `sender_id`, `sender_number`, `sender_name`, `type` (`"text"`, `"audio"`, `"image"`, `"video"`, `"sticker"`, `"document"`, etc.), `content` (text body when `type == "text"`, otherwise `None`), `timestamp`, `date`, `time`, and `sent_at`.

#### Option 1: `mark_as_read` with a fixed identifier

Use this when you are monitoring a **specific** contact or group and want to mark it as read in WhatsApp (clears the unread badge and sends blue ticks):

```python
import time
from pywhatsplay import WhatsAppClient

with WhatsAppClient.connect(headless=True) as wa:
    while True:
        time.sleep(1)
        for msg in wa.get_messages_from_contact("5511978220021", only_new=False):
            print(msg)
            wa.mark_as_read("5511978220021")
```

#### Option 2: `mark_as_read(msg["chat_id"])` for multiple chats

Use `msg["chat_id"]` when listening to **all** contacts and groups with `get_received_messages()`, because you don't know in advance which chat sent the message:

```python
import time
from pywhatsplay import WhatsAppClient

with WhatsAppClient.connect(headless=True) as wa:
    while True:
        time.sleep(1)
        for msg in wa.get_received_messages(only_unread=True, only_new=False):
            print(msg)
            wa.mark_as_read(msg["chat_id"])
```

#### Option 3: `only_new=True` vs `only_new=False`

- `only_new=True` *(default)*: Tracks seen message IDs in memory so each message is returned **only once** in a polling loop, **without** marking the chat as read on WhatsApp (no blue ticks, unread badge stays on your phone).
- `only_new=False`: Returns all matching messages every time it is called. Useful when paired with `wa.mark_as_read(...)` or when fetching recent history outside a loop.

```python
with WhatsAppClient.connect(headless=True) as wa:
    while True:
        time.sleep(1)
        for msg in wa.get_messages_from_contact("5511978220021", only_new=True):
            print("New message:", msg["content"])
```

---

## Mini Bot Example

A simple auto-reply bot that listens for unread private messages, replies to `!ping` and `!help`, and marks each handled chat as read:

```python
import time
from pywhatsplay import WhatsAppClient

with WhatsAppClient.connect(headless=True) as wa:
    print("Bot is running...")
    while True:
        time.sleep(1)
        for msg in wa.get_received_messages(only_unread=True, only_new=True):
            if msg["is_group"] or msg["type"] != "text":
                continue

            text = (msg["content"] or "").strip().lower()
            sender = msg["sender_number"]
            if not sender:
                continue

            if text == "!ping":
                wa.send_message_to_contact(sender, "pong!")
            elif text == "!help":
                wa.send_message_to_contact(
                    sender,
                    "Available commands:\n!ping - Check if bot is online\n!help - Show this message",
                )

            wa.mark_as_read(msg["chat_id"])
```

---

## Publishing to PyPI

```bash
pip install build twine
python -m build
twine upload dist/*
```

## License

MIT License — see [LICENSE](LICENSE).
