"""Names of people, from the contact store the bridge keeps in whatsapp.db.

A person can be stored under a phone number (<number>@s.whatsapp.net), a hidden ID (<id>@lid) or
both, and messages.sender can be a full JID or only the part before the "@".
"""
import contextlib
import os
import pathlib
import sqlite3
from typing import List, Optional, Set

PHONE, HIDDEN = "s.whatsapp.net", "lid"


def _user(jid: str) -> str:
    """The number or ID in a JID, without the device suffix ("123:4@lid" -> "123")."""
    return jid.partition("@")[0].partition(":")[0]


def _is_placeholder(name: Optional[str]) -> bool:
    """True for a missing name, or a number the bridge stored because it knew no name."""
    return not name or name.lstrip("+").isdigit()


class Names:
    """Name lookups for one tool call. Use as a context manager."""

    def __init__(self, messages_db: str):
        self._messages_db = messages_db
        self._contacts_db = os.path.join(os.path.dirname(os.path.abspath(messages_db)), "whatsapp.db")
        self._cache = {}

    def __enter__(self) -> "Names":
        self._messages = self._open(self._messages_db)
        self._contacts = self._open(self._contacts_db)
        return self

    def __exit__(self, *exc) -> None:
        for conn in (self._messages, self._contacts):
            if conn:
                conn.close()

    @staticmethod
    def _open(path: str) -> Optional[sqlite3.Connection]:
        # Read-only: a plain connect would create a missing file, and the bridge owns these.
        with contextlib.suppress(sqlite3.Error):
            return sqlite3.connect(pathlib.Path(path).absolute().as_uri() + "?mode=ro", uri=True)
        return None

    @staticmethod
    def _rows(conn: Optional[sqlite3.Connection], sql: str, params=()) -> list:
        if conn is None:
            return []
        try:
            return conn.execute(sql, params).fetchall()
        except sqlite3.Error:  # e.g. not paired yet: show IDs instead of failing
            return []

    def _aliases(self, user: str, server: str) -> List[str]:
        """The JID and, when known, the same person's JID of the other kind."""
        jids = [f"{user}@{server}"]
        if server == HIDDEN:
            rows = self._rows(self._contacts, "SELECT pn FROM whatsmeow_lid_map WHERE lid = ?", (user,))
            jids += [f"{row[0]}@{PHONE}" for row in rows]
        elif server == PHONE:
            rows = self._rows(self._contacts, "SELECT lid FROM whatsmeow_lid_map WHERE pn = ?", (user,))
            jids += [f"{row[0]}@{HIDDEN}" for row in rows]
        return jids

    def _name_of(self, jids: List[str]) -> Optional[str]:
        marks = ",".join("?" * len(jids))
        contacts = self._rows(
            self._contacts,
            "SELECT full_name, first_name, push_name, business_name FROM whatsmeow_contacts "
            f"WHERE their_jid IN ({marks})", jids)
        # Saved name first, then the profile name the person chose, over all their JIDs.
        for field in range(4):
            for row in contacts:
                if row[field]:
                    return row[field]
        chats = self._rows(self._messages, f"SELECT name FROM chats WHERE jid IN ({marks})", jids)
        return next((row[0] for row in chats if not _is_placeholder(row[0])), None)

    def person(self, jid: str) -> Optional[str]:
        """The name of a person, or None if it isn't known. Never a group's name."""
        if jid not in self._cache:
            self._cache[jid] = self._find(jid)
        return self._cache[jid]

    def _find(self, jid: str) -> Optional[str]:
        user, server = _user(jid), jid.partition("@")[2]
        if not user:
            return None
        if server == "c.us":  # old spelling of the phone number server
            server = PHONE
        if server:
            return None if server == "g.us" else self._name_of(self._aliases(user, server))
        # Only the ID was stored, so it can be of either kind. If that gives two people, don't guess.
        found = {self._name_of(self._aliases(user, kind)) for kind in (PHONE, HIDDEN)} - {None}
        return found.pop() if len(found) == 1 else None

    def sender(self, sender: str, is_from_me: bool = False) -> str:
        """What to show as the sender: "Me", their name, or the ID as stored."""
        return "Me" if is_from_me else self.person(sender or "") or sender

    def chat(self, jid: str, stored: Optional[str]) -> Optional[str]:
        """What to show as the chat's name. Groups keep the stored name."""
        if jid.partition("@")[2] not in (PHONE, HIDDEN):
            return stored
        return self.person(jid) or (_user(jid) if _is_placeholder(stored) else stored)

    def matching(self, query: str) -> Set[str]:
        """JIDs of the people whose name contains the query."""
        rows = self._rows(
            self._contacts,
            "SELECT their_jid FROM whatsmeow_contacts WHERE full_name LIKE :q OR first_name LIKE :q "
            "OR push_name LIKE :q OR business_name LIKE :q", {"q": f"%{query}%"})
        return {alias for (jid,) in rows for alias in self._aliases(_user(jid), jid.partition("@")[2])}
