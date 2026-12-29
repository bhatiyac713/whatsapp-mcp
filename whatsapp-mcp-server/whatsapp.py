import sqlite3
from datetime import datetime
from dataclasses import dataclass
from typing import Optional, List, Tuple
import os.path
import requests
import json
import sys
import contextlib
import mimetypes
import audio
from contact_names import Names

# Overridable so the server can run next to a bridge started with a different store/port.
MESSAGES_DB_PATH = os.environ.get("WHATSAPP_MESSAGES_DB") or os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'whatsapp-bridge', 'store', 'messages.db')
WHATSAPP_API_BASE_URL = os.environ.get("WHATSAPP_API_URL", "http://localhost:8080/api")

@dataclass
class Message:
    timestamp: datetime
    sender: str
    content: str
    is_from_me: bool
    chat_jid: str
    id: str
    chat_name: Optional[str] = None
    media_type: Optional[str] = None
    sender_name: Optional[str] = None  # "Me", a name, or the sender's ID if no name is known

@dataclass
class Chat:
    jid: str
    name: Optional[str]
    last_message_time: Optional[datetime]
    last_message: Optional[str] = None
    last_sender: Optional[str] = None
    last_is_from_me: Optional[bool] = None
    last_sender_name: Optional[str] = None
    unread_count: int = 0
    marked_unread: bool = False

    @property
    def is_group(self) -> bool:
        """Determine if chat is a group based on JID pattern."""
        return self.jid.endswith("@g.us")

@dataclass
class Contact:
    phone_number: str
    name: Optional[str]
    jid: str

@dataclass
class MessageContext:
    message: Message
    before: List[Message]
    after: List[Message]

def _with_names(messages: List[Message]) -> List[Message]:
    """Fill in who sent each message and what its chat is called."""
    with Names(MESSAGES_DB_PATH) as names:
        for message in messages:
            message.sender_name = names.sender(message.sender, message.is_from_me)
            message.chat_name = names.chat(message.chat_jid, message.chat_name)
    return messages

# What every chat query selects, for a chat "c" and its last message "m".
# The bridge keeps the unread state (whatsapp-bridge/unread.go).
CHAT_COLUMNS = """
                c.jid,
                c.name,
                c.last_message_time,
                m.content as last_message,
                m.sender as last_sender,
                m.is_from_me as last_is_from_me,
                c.unread_base + (SELECT COUNT(*) FROM unread_messages u WHERE u.chat_jid = c.jid) as unread_count,
                c.marked_unread"""

def _last_message_join(wanted: bool) -> str:
    """Joins a chat's last message as "m". If it isn't wanted, its columns are NULL."""
    return f"""
            LEFT JOIN messages m ON c.jid = m.chat_jid
                AND c.last_message_time = m.timestamp{"" if wanted else " AND 0"}"""

def _chats_from_rows(rows: list) -> List[Chat]:
    """Chats from rows of CHAT_COLUMNS, with names filled in."""
    with Names(MESSAGES_DB_PATH) as names:
        return [
            Chat(
                jid=jid,
                name=names.chat(jid, name),
                last_message_time=datetime.fromisoformat(time) if time else None,
                last_message=last_message,
                last_sender=last_sender,
                last_is_from_me=last_is_from_me,
                last_sender_name=names.sender(last_sender, last_is_from_me) if last_sender else None,
                unread_count=unread_count,
                marked_unread=bool(marked_unread),
            )
            for jid, name, time, last_message, last_sender, last_is_from_me, unread_count, marked_unread in rows
        ]

def format_message(message: Message, show_chat_info: bool = True) -> None:
    """Print a single message with consistent formatting."""
    output = ""
    
    if show_chat_info and message.chat_name:
        output += f"[{message.timestamp:%Y-%m-%d %H:%M:%S}] Chat: {message.chat_name} "
    else:
        output += f"[{message.timestamp:%Y-%m-%d %H:%M:%S}] "
        
    content_prefix = ""
    if hasattr(message, 'media_type') and message.media_type:
        content_prefix = f"[{message.media_type} - Message ID: {message.id} - Chat JID: {message.chat_jid}] "
    
    try:
        output += f"From: {message.sender_name or message.sender}: {content_prefix}{message.content}\n"
    except Exception as e:
        print(f"Error formatting message: {e}")
    return output

def format_messages_list(messages: List[Message], show_chat_info: bool = True) -> None:
    output = ""
    if not messages:
        output += "No messages to display."
        return output
    
    for message in messages:
        output += format_message(message, show_chat_info)
    return output

def list_messages(
    after: Optional[str] = None,
    before: Optional[str] = None,
    sender_phone_number: Optional[str] = None,
    chat_jid: Optional[str] = None,
    query: Optional[str] = None,
    limit: int = 20,
    page: int = 0,
    include_context: bool = True,
    context_before: int = 1,
    context_after: int = 1
) -> List[Message]:
    """Get messages matching the specified criteria with optional context."""
    try:
        conn = sqlite3.connect(MESSAGES_DB_PATH)
        cursor = conn.cursor()
        
        # Build base query
        query_parts = ["SELECT messages.timestamp, messages.sender, chats.name, messages.content, messages.is_from_me, chats.jid, messages.id, messages.media_type FROM messages"]
        query_parts.append("JOIN chats ON messages.chat_jid = chats.jid")
        where_clauses = []
        params = []
        
        # Add filters
        if after:
            try:
                after = datetime.fromisoformat(after)
            except ValueError:
                raise ValueError(f"Invalid date format for 'after': {after}. Please use ISO-8601 format.")
            
            where_clauses.append("messages.timestamp > ?")
            params.append(after)

        if before:
            try:
                before = datetime.fromisoformat(before)
            except ValueError:
                raise ValueError(f"Invalid date format for 'before': {before}. Please use ISO-8601 format.")
            
            where_clauses.append("messages.timestamp < ?")
            params.append(before)

        if sender_phone_number:
            where_clauses.append("messages.sender = ?")
            params.append(sender_phone_number)
            
        if chat_jid:
            where_clauses.append("messages.chat_jid = ?")
            params.append(chat_jid)
            
        if query:
            where_clauses.append("LOWER(messages.content) LIKE LOWER(?)")
            params.append(f"%{query}%")
            
        if where_clauses:
            query_parts.append("WHERE " + " AND ".join(where_clauses))
            
        # Add pagination
        offset = page * limit
        query_parts.append("ORDER BY messages.timestamp DESC")
        query_parts.append("LIMIT ? OFFSET ?")
        params.extend([limit, offset])
        
        cursor.execute(" ".join(query_parts), tuple(params))
        messages = cursor.fetchall()
        
        result = []
        for msg in messages:
            message = Message(
                timestamp=datetime.fromisoformat(msg[0]),
                sender=msg[1],
                chat_name=msg[2],
                content=msg[3],
                is_from_me=msg[4],
                chat_jid=msg[5],
                id=msg[6],
                media_type=msg[7]
            )
            result.append(message)
            
        if include_context and result:
            # Add context for each message
            messages_with_context = []
            for msg in result:
                context = get_message_context(msg.id, context_before, context_after)
                messages_with_context.extend(context.before)
                messages_with_context.append(context.message)
                messages_with_context.extend(context.after)
            
            return format_messages_list(_with_names(messages_with_context), show_chat_info=True)
            
        # Format and display messages without context
        return format_messages_list(_with_names(result), show_chat_info=True)
        
    except sqlite3.Error as e:
        print(f"Database error: {e}")
        return []
    finally:
        if 'conn' in locals():
            conn.close()


def get_message_context(
    message_id: str,
    before: int = 5,
    after: int = 5
) -> MessageContext:
    """Get context around a specific message."""
    try:
        conn = sqlite3.connect(MESSAGES_DB_PATH)
        cursor = conn.cursor()
        
        # Get the target message first
        cursor.execute("""
            SELECT messages.timestamp, messages.sender, chats.name, messages.content, messages.is_from_me, chats.jid, messages.id, messages.chat_jid, messages.media_type
            FROM messages
            JOIN chats ON messages.chat_jid = chats.jid
            WHERE messages.id = ?
        """, (message_id,))
        msg_data = cursor.fetchone()
        
        if not msg_data:
            raise ValueError(f"Message with ID {message_id} not found")
            
        target_message = Message(
            timestamp=datetime.fromisoformat(msg_data[0]),
            sender=msg_data[1],
            chat_name=msg_data[2],
            content=msg_data[3],
            is_from_me=msg_data[4],
            chat_jid=msg_data[5],
            id=msg_data[6],
            media_type=msg_data[8]
        )
        
        # Get messages before
        cursor.execute("""
            SELECT messages.timestamp, messages.sender, chats.name, messages.content, messages.is_from_me, chats.jid, messages.id, messages.media_type
            FROM messages
            JOIN chats ON messages.chat_jid = chats.jid
            WHERE messages.chat_jid = ? AND messages.timestamp < ?
            ORDER BY messages.timestamp DESC
            LIMIT ?
        """, (msg_data[7], msg_data[0], before))
        
        before_messages = []
        for msg in cursor.fetchall():
            before_messages.append(Message(
                timestamp=datetime.fromisoformat(msg[0]),
                sender=msg[1],
                chat_name=msg[2],
                content=msg[3],
                is_from_me=msg[4],
                chat_jid=msg[5],
                id=msg[6],
                media_type=msg[7]
            ))
        
        # Get messages after
        cursor.execute("""
            SELECT messages.timestamp, messages.sender, chats.name, messages.content, messages.is_from_me, chats.jid, messages.id, messages.media_type
            FROM messages
            JOIN chats ON messages.chat_jid = chats.jid
            WHERE messages.chat_jid = ? AND messages.timestamp > ?
            ORDER BY messages.timestamp ASC
            LIMIT ?
        """, (msg_data[7], msg_data[0], after))
        
        after_messages = []
        for msg in cursor.fetchall():
            after_messages.append(Message(
                timestamp=datetime.fromisoformat(msg[0]),
                sender=msg[1],
                chat_name=msg[2],
                content=msg[3],
                is_from_me=msg[4],
                chat_jid=msg[5],
                id=msg[6],
                media_type=msg[7]
            ))
        
        _with_names([target_message, *before_messages, *after_messages])
        return MessageContext(
            message=target_message,
            before=before_messages,
            after=after_messages
        )
        
    except sqlite3.Error as e:
        print(f"Database error: {e}")
        raise
    finally:
        if 'conn' in locals():
            conn.close()


def list_chats(
    query: Optional[str] = None,
    limit: int = 20,
    page: int = 0,
    include_last_message: bool = True,
    sort_by: str = "last_active"
) -> List[Chat]:
    """Get chats matching the specified criteria."""
    try:
        conn = sqlite3.connect(MESSAGES_DB_PATH)
        cursor = conn.cursor()
        
        # Build base query
        query_parts = [f"SELECT {CHAT_COLUMNS} FROM chats c", _last_message_join(include_last_message)]
        params = []

        if query:
            pattern = f"%{query}%"
            with Names(MESSAGES_DB_PATH) as names:
                named = sorted(names.matching(query))
            query_parts.append(f"""WHERE (LOWER(c.name) LIKE LOWER(?) OR c.jid LIKE ?
                OR c.jid IN ({",".join("?" * len(named))}))""")
            params.extend([pattern, pattern, *named])

        # Two messages can share the last timestamp: still one row per chat.
        query_parts.append("GROUP BY c.jid")

        # Add sorting
        order_by = "c.last_message_time DESC" if sort_by == "last_active" else "c.name"
        query_parts.append(f"ORDER BY {order_by}")
        
        # Add pagination
        offset = (page ) * limit
        query_parts.append("LIMIT ? OFFSET ?")
        params.extend([limit, offset])
        
        cursor.execute(" ".join(query_parts), tuple(params))
        chats = cursor.fetchall()
        
        return _chats_from_rows(chats)
        
    except sqlite3.Error as e:
        print(f"Database error: {e}")
        return []
    finally:
        if 'conn' in locals():
            conn.close()


def search_contacts(query: str) -> List[Contact]:
    """Search contacts by name or phone number."""
    try:
        conn = sqlite3.connect(MESSAGES_DB_PATH)
        cursor = conn.cursor()
        
        # Split query into characters to support partial matching
        search_pattern = '%' +query + '%'
        
        with Names(MESSAGES_DB_PATH) as names:
            named = sorted(names.matching(query))
        cursor.execute(f"""
            SELECT DISTINCT 
                jid,
                name
            FROM chats
            WHERE 
                (LOWER(name) LIKE LOWER(?) OR LOWER(jid) LIKE LOWER(?) OR jid IN ({",".join("?" * len(named))}))
                AND jid NOT LIKE '%@g.us'
            ORDER BY name, jid
            LIMIT 50
        """, (search_pattern, search_pattern, *named))
        
        contacts = cursor.fetchall()
        
        with Names(MESSAGES_DB_PATH) as names:
            result = [Contact(phone_number=jid.split('@')[0], name=names.chat(jid, name), jid=jid)
                      for jid, name in contacts]
        return result
        
    except sqlite3.Error as e:
        print(f"Database error: {e}")
        return []
    finally:
        if 'conn' in locals():
            conn.close()


def get_contact_chats(jid: str, limit: int = 20, page: int = 0) -> List[Chat]:
    """Get all chats involving the contact.
    
    Args:
        jid: The contact's JID to search for
        limit: Maximum number of chats to return (default 20)
        page: Page number for pagination (default 0)
    """
    try:
        conn = sqlite3.connect(MESSAGES_DB_PATH)
        cursor = conn.cursor()
        
        cursor.execute(f"""
            SELECT DISTINCT {CHAT_COLUMNS}
            FROM chats c
            JOIN messages m ON c.jid = m.chat_jid
            WHERE m.sender = ? OR c.jid = ?
            ORDER BY c.last_message_time DESC
            LIMIT ? OFFSET ?
        """, (jid, jid, limit, page * limit))
        
        chats = cursor.fetchall()
        
        return _chats_from_rows(chats)
        
    except sqlite3.Error as e:
        print(f"Database error: {e}")
        return []
    finally:
        if 'conn' in locals():
            conn.close()


def get_last_interaction(jid: str) -> str:
    """Get most recent message involving the contact."""
    try:
        conn = sqlite3.connect(MESSAGES_DB_PATH)
        cursor = conn.cursor()
        
        cursor.execute("""
            SELECT 
                m.timestamp,
                m.sender,
                c.name,
                m.content,
                m.is_from_me,
                c.jid,
                m.id,
                m.media_type
            FROM messages m
            JOIN chats c ON m.chat_jid = c.jid
            WHERE m.sender = ? OR c.jid = ?
            ORDER BY m.timestamp DESC
            LIMIT 1
        """, (jid, jid))
        
        msg_data = cursor.fetchone()
        
        if not msg_data:
            return None
            
        message = Message(
            timestamp=datetime.fromisoformat(msg_data[0]),
            sender=msg_data[1],
            chat_name=msg_data[2],
            content=msg_data[3],
            is_from_me=msg_data[4],
            chat_jid=msg_data[5],
            id=msg_data[6],
            media_type=msg_data[7]
        )
        
        return format_message(_with_names([message])[0])
        
    except sqlite3.Error as e:
        print(f"Database error: {e}")
        return None
    finally:
        if 'conn' in locals():
            conn.close()


def get_chat(chat_jid: str, include_last_message: bool = True) -> Optional[Chat]:
    """Get chat metadata by JID."""
    try:
        conn = sqlite3.connect(MESSAGES_DB_PATH)
        cursor = conn.cursor()
        
        query = f"""
            SELECT {CHAT_COLUMNS}
            FROM chats c
        """
        
        query += _last_message_join(include_last_message)
        query += " WHERE c.jid = ?"
        
        cursor.execute(query, (chat_jid,))
        chat_data = cursor.fetchone()
        
        if not chat_data:
            return None
            
        return _chats_from_rows([chat_data])[0]
        
    except sqlite3.Error as e:
        print(f"Database error: {e}")
        return None
    finally:
        if 'conn' in locals():
            conn.close()


def get_direct_chat_by_contact(sender_phone_number: str) -> Optional[Chat]:
    """Get chat metadata by sender phone number."""
    try:
        conn = sqlite3.connect(MESSAGES_DB_PATH)
        cursor = conn.cursor()
        
        cursor.execute(f"""
            SELECT {CHAT_COLUMNS}
            FROM chats c
            LEFT JOIN messages m ON c.jid = m.chat_jid 
                AND c.last_message_time = m.timestamp
            WHERE c.jid LIKE ? AND c.jid NOT LIKE '%@g.us'
            LIMIT 1
        """, (f"%{sender_phone_number}%",))
        
        chat_data = cursor.fetchone()
        
        if not chat_data:
            return None
            
        return _chats_from_rows([chat_data])[0]
        
    except sqlite3.Error as e:
        print(f"Database error: {e}")
        return None
    finally:
        if 'conn' in locals():
            conn.close()

def send_message(recipient: str, message: str) -> Tuple[bool, str]:
    try:
        # Validate input
        if not recipient:
            return False, "Recipient must be provided"
        
        url = f"{WHATSAPP_API_BASE_URL}/send"
        payload = {
            "recipient": recipient,
            "message": message,
        }
        
        response = requests.post(url, json=payload)
        
        # Check if the request was successful
        if response.status_code == 200:
            result = response.json()
            return result.get("success", False), result.get("message", "Unknown response")
        else:
            return False, f"Error: HTTP {response.status_code} - {response.text}"
            
    except requests.RequestException as e:
        return False, f"Request error: {str(e)}"
    except json.JSONDecodeError:
        return False, f"Error parsing response: {response.text}"
    except Exception as e:
        return False, f"Unexpected error: {str(e)}"

def send_file(recipient: str, media_path: str) -> Tuple[bool, str]:
    try:
        # Validate input
        if not recipient:
            return False, "Recipient must be provided"
        
        if not media_path:
            return False, "Media path must be provided"
        
        if not os.path.isfile(media_path):
            return False, f"Media file not found: {media_path}"
        
        url = f"{WHATSAPP_API_BASE_URL}/send"
        payload = {
            "recipient": recipient,
            "media_path": media_path
        }
        
        response = requests.post(url, json=payload)
        
        # Check if the request was successful
        if response.status_code == 200:
            result = response.json()
            return result.get("success", False), result.get("message", "Unknown response")
        else:
            return False, f"Error: HTTP {response.status_code} - {response.text}"
            
    except requests.RequestException as e:
        return False, f"Request error: {str(e)}"
    except json.JSONDecodeError:
        return False, f"Error parsing response: {response.text}"
    except Exception as e:
        return False, f"Unexpected error: {str(e)}"

def send_audio_message(recipient: str, media_path: str) -> Tuple[bool, str]:
    try:
        # Validate input
        if not recipient:
            return False, "Recipient must be provided"
        
        if not media_path:
            return False, "Media path must be provided"
        
        if not os.path.isfile(media_path):
            return False, f"Media file not found: {media_path}"

        if not media_path.endswith(".ogg"):
            try:
                media_path = audio.convert_to_opus_ogg_temp(media_path)
            except Exception as e:
                return False, f"Error converting file to opus ogg. You likely need to install ffmpeg: {str(e)}"
        
        url = f"{WHATSAPP_API_BASE_URL}/send"
        payload = {
            "recipient": recipient,
            "media_path": media_path
        }
        
        response = requests.post(url, json=payload)
        
        # Check if the request was successful
        if response.status_code == 200:
            result = response.json()
            return result.get("success", False), result.get("message", "Unknown response")
        else:
            return False, f"Error: HTTP {response.status_code} - {response.text}"
            
    except requests.RequestException as e:
        return False, f"Request error: {str(e)}"
    except json.JSONDecodeError:
        return False, f"Error parsing response: {response.text}"
    except Exception as e:
        return False, f"Unexpected error: {str(e)}"

def download_media_detail(message_id: str, chat_jid: str) -> Tuple[Optional[str], str]:
    """Download media through the bridge. Returns (local path, "") or (None, the bridge's error).

    Can take up to about a minute: when the media link has expired, the bridge asks the phone to
    re-upload the file and waits for it.
    """
    try:
        response = requests.post(f"{WHATSAPP_API_BASE_URL}/download",
                                 json={"message_id": message_id, "chat_jid": chat_jid}, timeout=120)
    except requests.RequestException as e:
        return None, f"bridge unreachable: {e}"
    try:
        result = response.json()
    except ValueError:
        result = {"message": response.text.strip()[:300]}
    if response.status_code == 200 and result.get("success") and result.get("path"):
        return result["path"], ""
    error = result.get("message") or f"HTTP {response.status_code}"
    print(f"whatsapp: media download failed: {error}", file=sys.stderr, flush=True)
    return None, error


def download_media(message_id: str, chat_jid: str) -> Optional[str]:
    """Download media from a message and return the local file path, or None."""
    return download_media_detail(message_id, chat_jid)[0]


# ---------------------------------------------------------------------------------------------
# Media content (get_media): download through the bridge, return the bytes, delete the file.
# ---------------------------------------------------------------------------------------------


# Largest file get_media will return. This guards the server's memory (the file is held and
# base64-encoded in RAM), not any client or model limit. Bigger files get metadata only.
MEDIA_MAX_BYTES = int(os.environ.get("WHATSAPP_MEDIA_MAX_BYTES", str(25 * 1024 * 1024)))
# Where the bridge writes media (it is the bridge's store directory).
MEDIA_DIR = os.environ.get("WHATSAPP_STORE_DIR") or os.path.dirname(os.path.abspath(MESSAGES_DB_PATH))

_MAGIC = [(b"\xff\xd8\xff", "image/jpeg"), (b"\x89PNG\r\n\x1a\n", "image/png"),
          (b"GIF8", "image/gif"), (b"%PDF-", "application/pdf")]


def _sniff(data: bytes, filename: str, media_type: str) -> str:
    """Best-guess MIME type: magic bytes first, then the file name."""
    for magic, mime in _MAGIC:
        if data.startswith(magic):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    guessed = mimetypes.guess_type(filename or "")[0]
    if guessed:
        return guessed
    return {"audio": "audio/ogg", "video": "video/mp4", "image": "image/jpeg"}.get(
        media_type, "application/octet-stream")


def get_media_info(message_id: str, chat_jid: str) -> Optional[dict]:
    """media_type, filename and size of a message, or None if it has no media."""
    conn = sqlite3.connect(MESSAGES_DB_PATH)
    try:
        row = conn.execute(
            "SELECT media_type, filename, file_length FROM messages WHERE id = ? AND chat_jid = ?",
            (message_id, chat_jid),
        ).fetchone()
    finally:
        conn.close()
    if not row or not row[0]:
        return None
    return {"media_type": row[0], "filename": row[1] or "", "size": row[2] or 0}


def _inside(path: str, directory: str) -> bool:
    real, base = os.path.realpath(path), os.path.realpath(directory)
    return os.path.commonpath([real, base]) == base and real != base


def fetch_media(message_id: str, chat_jid: str, max_bytes: Optional[int] = None) -> dict:
    """Download a message's media and read it into memory, then delete the local copy.

    Returns {"ok": bool, "meta": {...}, "mime": str, "data": bytes | None, "error": str}.
    "data" is None when the file is over the size limit.
    Nothing here logs the file name or the contents.
    """
    max_bytes = MEDIA_MAX_BYTES if max_bytes is None else max_bytes
    info = get_media_info(message_id, chat_jid)
    if info is None:
        return {"ok": False, "error": "Message not found or has no media"}
    meta = dict(info)
    if info["size"] > max_bytes:  # known from the message, so skip the download
        return {"ok": True, "meta": meta, "mime": _sniff(b"", info["filename"], info["media_type"]),
                "data": None, "error": f"File is larger than the {max_bytes}-byte limit"}
    path, error = download_media_detail(message_id, chat_jid)
    if not path:
        return {"ok": False, "meta": meta, "error": error or "Download failed"}
    if not _inside(path, MEDIA_DIR):
        return {"ok": False, "meta": meta, "error": "Bridge returned a path outside the media directory"}
    try:
        size = os.path.getsize(path)
        meta["size"] = size
        if size > max_bytes:
            return {"ok": True, "meta": meta, "mime": _sniff(b"", info["filename"], info["media_type"]),
                    "data": None, "error": f"File is larger than the {max_bytes}-byte limit"}
        with open(path, "rb") as f:
            data = f.read()
    finally:
        with contextlib.suppress(OSError):
            os.remove(path)
    mime = _sniff(data, info["filename"], info["media_type"])
    return {"ok": True, "meta": meta, "mime": mime, "data": data, "error": ""}
