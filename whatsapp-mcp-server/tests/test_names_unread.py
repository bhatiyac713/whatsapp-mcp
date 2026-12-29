"""Sender names and unread counts. All names, numbers and messages are made up."""
import asyncio
import os
import sqlite3
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

GROUP = "120363000000000001@g.us"
ANA, ANA_LID = "15550000001", "900000000000001"   # saved contact, writes under her hidden ID
BEN = "15550000002"                               # not saved, has a profile name
CLEO_LID = "900000000000003"                      # profile name only, phone number unknown
NOBODY = "15550000009"
DAN = "15550000004"                               # direct chat stored with a number as its name


@pytest.fixture
def wa(tmp_path, monkeypatch):
    conn = sqlite3.connect(tmp_path / "messages.db")
    conn.executescript(f"""
        CREATE TABLE chats (jid TEXT PRIMARY KEY, name TEXT, last_message_time TIMESTAMP,
            unread_base INTEGER NOT NULL DEFAULT 0, counted_up_to INTEGER NOT NULL DEFAULT 0,
            marked_unread BOOLEAN NOT NULL DEFAULT 0);
        CREATE TABLE unread_messages (chat_jid TEXT, id TEXT, timestamp INTEGER, PRIMARY KEY (chat_jid, id));
        CREATE TABLE messages (id TEXT, chat_jid TEXT, sender TEXT, content TEXT, timestamp TIMESTAMP,
            is_from_me BOOLEAN, media_type TEXT, filename TEXT, file_length INTEGER, PRIMARY KEY (id, chat_jid));
        INSERT INTO chats VALUES ('{GROUP}', 'Book club {NOBODY}', '2026-01-01 10:00:09+00:00', 2, 0, 0);
        INSERT INTO chats VALUES ('{DAN}@s.whatsapp.net', '15550000000', '2026-01-01 09:00:00+00:00', 0, 0, 1);
        INSERT INTO unread_messages VALUES ('{GROUP}', 'x', 1);
    """)
    conn.commit()
    conn.close()
    conn = sqlite3.connect(tmp_path / "whatsapp.db")
    conn.executescript(f"""
        CREATE TABLE whatsmeow_contacts (our_jid TEXT, their_jid TEXT, first_name TEXT, full_name TEXT,
            push_name TEXT, business_name TEXT, redacted_phone TEXT);
        CREATE TABLE whatsmeow_lid_map (lid TEXT PRIMARY KEY, pn TEXT UNIQUE NOT NULL);
        INSERT INTO whatsmeow_contacts VALUES
            ('me', '{ANA}@s.whatsapp.net', 'Ana', 'Ana Example', '', '', ''),
            ('me', '{ANA_LID}@lid', '', '', 'ana!!', '', ''),
            ('me', '{BEN}@s.whatsapp.net', '', '', 'Ben Profile', '', ''),
            ('me', '{CLEO_LID}@lid', NULL, NULL, 'Cleo Profile', NULL, NULL),
            ('me', '{DAN}@s.whatsapp.net', '', 'Dan Example', '', '', '');
        INSERT INTO whatsmeow_lid_map VALUES ('{ANA_LID}', '{ANA}');
    """)
    conn.commit()
    conn.close()
    monkeypatch.setenv("WHATSAPP_MESSAGES_DB", str(tmp_path / "messages.db"))
    for mod in ("whatsapp", "main"):
        sys.modules.pop(mod, None)
    import whatsapp
    whatsapp.tmp = tmp_path
    return whatsapp


def add(wa, mid, sender, second=1, chat=GROUP, from_me=False):
    conn = sqlite3.connect(wa.MESSAGES_DB_PATH)
    conn.execute("INSERT INTO messages VALUES (?, ?, ?, 'text', ?, ?, '', '', 0)",
                 (mid, chat, sender, f"2026-01-01 10:00:0{second}+00:00", from_me))
    conn.commit()
    conn.close()


@pytest.mark.parametrize("sender, shown", [
    (BEN, "Ben Profile"),                          # group member without a direct chat, live format
    (f"{BEN}@s.whatsapp.net", "Ben Profile"),      # history sync format
    (f"{BEN}:12@s.whatsapp.net", "Ben Profile"),   # with a device number
    (ANA_LID, "Ana Example"),                      # hidden ID: the saved name beats the profile name
    (f"{ANA_LID}@lid", "Ana Example"),
    (f"{CLEO_LID}@lid", "Cleo Profile"),
    (CLEO_LID, "Cleo Profile"),
    (NOBODY, NOBODY),                              # unknown, although a group's name contains the number
    (f"{NOBODY}@s.whatsapp.net", f"{NOBODY}@s.whatsapp.net"),
    ("120363000000000001", "120363000000000001"),  # a group's ID is not a person
])
def test_sender_shown(wa, sender, shown):
    add(wa, "m", sender)
    assert f"From: {shown}: text" in wa.list_messages(include_context=False)
    assert f"From: {shown}: text" in wa.list_messages()
    assert wa.get_message_context("m").message.sender_name == shown


def test_own_messages_say_me(wa):
    add(wa, "m", BEN, from_me=True)
    assert "From: Me: text" in wa.list_messages(include_context=False)


def test_ambiguous_id_is_not_guessed(wa):
    conn = sqlite3.connect(wa.tmp / "whatsapp.db")
    conn.execute(f"INSERT INTO whatsmeow_contacts VALUES ('me', '{BEN}@lid', '', '', 'Someone Else', '', '')")
    conn.commit()
    conn.close()
    add(wa, "m", BEN)
    assert wa.get_message_context("m").message.sender_name == BEN


def test_without_contact_store(wa):
    os.remove(wa.tmp / "whatsapp.db")
    add(wa, "m", BEN)
    assert wa.get_message_context("m").message.sender_name == BEN
    assert not os.path.exists(wa.tmp / "whatsapp.db")  # looking must not create it


def test_chats(wa):
    add(wa, "a", BEN, second=9)
    add(wa, "b", f"{ANA_LID}@lid", second=9)  # same second: still one row for the chat
    group, dan = wa.list_chats()
    assert (group.jid, group.unread_count, group.marked_unread) == (GROUP, 3, False)
    assert group.last_sender_name in ("Ben Profile", "Ana Example")
    # The stored name is a number (it can even be the user's own), so the contact's name replaces it.
    assert (dan.name, dan.unread_count, dan.marked_unread) == ("Dan Example", 0, True)
    assert wa.get_chat(GROUP).unread_count == 3
    assert [c.unread_count for c in wa.get_contact_chats(BEN)] == [3]
    assert wa.get_direct_chat_by_contact(DAN).name == "Dan Example"


def test_chats_without_last_message(wa):
    add(wa, "a", BEN, second=9)
    chats = wa.list_chats(include_last_message=False)
    assert [(c.last_message, c.unread_count) for c in chats] == [(None, 3), (None, 0)]
    assert wa.get_chat(GROUP, include_last_message=False).last_message is None


def test_search_finds_names_from_the_contact_store(wa):
    assert [c.jid for c in wa.list_chats(query="dan ex")] == [f"{DAN}@s.whatsapp.net"]
    assert [c.name for c in wa.search_contacts("dan")] == ["Dan Example"]
    assert wa.search_contacts("no such person") == []


def test_unnamed_direct_chat_shows_its_own_number(wa):
    conn = sqlite3.connect(wa.tmp / "whatsapp.db")
    conn.execute("DELETE FROM whatsmeow_contacts")
    conn.commit()
    conn.close()
    assert wa.get_chat(f"{DAN}@s.whatsapp.net").name == DAN


def test_tool_returns_unread_count(wa):
    import main
    from fastmcp import Client

    async def call():
        async with Client(main.mcp) as client:
            return (await client.call_tool("list_chats", {})).structured_content["result"]
    assert [c["unread_count"] for c in asyncio.run(call())] == [3, 0]
