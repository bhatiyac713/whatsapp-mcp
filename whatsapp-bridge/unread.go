package main

import (
	"context"
	"database/sql"
	"fmt"
	"time"

	"go.mau.fi/whatsmeow"
	waProto "go.mau.fi/whatsmeow/binary/proto"
	"go.mau.fi/whatsmeow/proto/waHistorySync"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	waLog "go.mau.fi/whatsmeow/util/log"
	"google.golang.org/protobuf/reflect/protoreflect"
)

// Unread state per chat. The MCP server reports unread_base + the chat's rows in unread_messages.
//   - unread_base: the count WhatsApp gave us in the pairing history sync.
//   - unread_messages: messages that arrived since. IDs rather than a counter, so a redelivered
//     message isn't counted twice and a receipt can cover only part of them.
//   - counted_up_to (unix seconds): older messages are already read or included in unread_base.
//   - marked_unread: "Mark as unread" in the app, which has no number.
var unreadColumns = []string{
	"unread_base INTEGER NOT NULL DEFAULT 0",
	"counted_up_to INTEGER NOT NULL DEFAULT 0",
	"marked_unread BOOLEAN NOT NULL DEFAULT 0",
}

func migrateUnread(db *sql.DB) error {
	var existing int
	if err := db.QueryRow("SELECT COUNT(*) FROM pragma_table_info('chats') WHERE name = 'marked_unread'").Scan(&existing); err != nil {
		return err
	}
	tx, err := db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if existing == 0 {
		for _, col := range unreadColumns {
			if _, err := tx.Exec("ALTER TABLE chats ADD COLUMN " + col); err != nil {
				return err
			}
		}
	}
	if _, err := tx.Exec(`CREATE TABLE IF NOT EXISTS unread_messages (
		chat_jid TEXT,
		id TEXT,
		timestamp INTEGER,
		PRIMARY KEY (chat_jid, id)
	)`); err != nil {
		return err
	}
	return tx.Commit()
}

// AddUnread counts an incoming message, unless it was already read, counted or stored.
// Call it after StoreChat and before StoreMessage.
func (store *MessageStore) AddUnread(chatJID, id string, ts time.Time) error {
	_, err := store.db.Exec(`
		INSERT OR IGNORE INTO unread_messages (chat_jid, id, timestamp)
		SELECT jid, ?, ? FROM chats
		WHERE jid = ? AND counted_up_to <= ?
			AND NOT EXISTS (SELECT 1 FROM messages WHERE id = ? AND chat_jid = ?)`,
		id, ts.Unix(), chatJID, ts.Unix(), id, chatJID)
	return err
}

// MarkRead marks everything in a chat up to ts as read.
func (store *MessageStore) MarkRead(chatJID string, ts time.Time) error {
	return store.setCounted(chatJID, 0, false, ts, false)
}

// SetUnreadSnapshot takes over WhatsApp's own count from a history sync, where newest is the time
// of the newest message in it. A snapshot that is older than what we know is ignored.
func (store *MessageStore) SetUnreadSnapshot(chatJID string, count uint32, marked bool, newest time.Time) error {
	return store.setCounted(chatJID, count, marked, newest, true)
}

func (store *MessageStore) setCounted(chatJID string, base uint32, marked bool, ts time.Time, onlyNewer bool) error {
	tx, err := store.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	res, err := tx.Exec(`
		UPDATE chats SET unread_base = ?, marked_unread = ?, counted_up_to = MAX(counted_up_to, ?)
		WHERE jid = ? AND (NOT ? OR counted_up_to < ?)`,
		base, marked, ts.Unix(), chatJID, onlyNewer, ts.Unix())
	if err != nil {
		return err
	}
	if n, err := res.RowsAffected(); err != nil || n == 0 {
		return err
	}
	if _, err := tx.Exec("DELETE FROM unread_messages WHERE chat_jid = ? AND timestamp <= ?", chatJID, ts.Unix()); err != nil {
		return err
	}
	return tx.Commit()
}

// MarkUnread records the app's "Mark as unread" flag.
func (store *MessageStore) MarkUnread(chatJID string) error {
	_, err := store.db.Exec("UPDATE chats SET marked_unread = 1 WHERE jid = ?", chatJID)
	return err
}

// newestOf returns the time of the newest of the given messages, or false if we know none of them.
func (store *MessageStore) newestOf(chatJIDs []string, ids []types.MessageID) (time.Time, bool, error) {
	var newest time.Time
	for _, chatJID := range chatJIDs {
		for _, id := range ids {
			var ts time.Time
			var unix int64
			err := store.db.QueryRow("SELECT timestamp FROM unread_messages WHERE chat_jid = ? AND id = ?", chatJID, id).Scan(&unix)
			if err == nil {
				ts = time.Unix(unix, 0)
			} else if err == sql.ErrNoRows {
				err = store.db.QueryRow("SELECT timestamp FROM messages WHERE chat_jid = ? AND id = ?", chatJID, id).Scan(&ts)
			}
			if err != nil && err != sql.ErrNoRows {
				return time.Time{}, false, err
			}
			if ts.After(newest) {
				newest = ts
			}
		}
	}
	return newest, !newest.IsZero(), nil
}

// chatAliases returns the JIDs a direct chat can be stored under: WhatsApp uses the phone number
// or a hidden ID (LID), and a receipt doesn't always use the same one as the message.
func chatAliases(client *whatsmeow.Client, chat types.JID) []string {
	aliases := []string{chat.String()}
	if client == nil || client.Store == nil || client.Store.LIDs == nil {
		return aliases
	}
	var alt types.JID
	var err error
	switch chat.Server {
	case types.HiddenUserServer:
		alt, err = client.Store.LIDs.GetPNForLID(context.Background(), chat)
	case types.DefaultUserServer:
		alt, err = client.Store.LIDs.GetLIDForPN(context.Background(), chat)
	}
	if err == nil && !alt.IsEmpty() {
		aliases = append(aliases, alt.String())
	}
	return aliases
}

// countsAsUnread reports whether the app's badge counts this message. Reactions, edits, deletions
// and other bookkeeping don't count, nor do status updates and channels, which aren't chats.
func countsAsUnread(msg *events.Message) bool {
	return !msg.Info.IsFromMe && isVisibleMessage(msg)
}

func isVisibleMessage(msg *events.Message) bool {
	if msg.IsEdit || msg.Info.Chat.Server == types.BroadcastServer || msg.Info.Chat.Server == types.NewsletterServer {
		return false
	}
	return hasVisibleContent(msg.Message)
}

// invisibleFields are message types that show no new message in the chat. Anything else, including
// types added later, counts. An album is a header for photos that arrive as messages of their own.
var invisibleFields = map[protoreflect.Name]bool{
	"albumMessage":                               true,
	"encEventResponseMessage":                    true,
	"groupRootKeyShare":                          true,
	"messageHistoryBundle":                       true,
	"messageHistoryNotice":                       true,
	"pollAddOptionMessage":                       true,
	"rootSecretDistributeMessage":                true,
	"scheduledCallEditMessage":                   true,
	"stickerSyncRmrMessage":                      true,
	"messageContextInfo":                         true,
	"senderKeyDistributionMessage":               true,
	"fastRatchetKeySenderKeyDistributionMessage": true,
	"protocolMessage":                            true,
	"reactionMessage":                            true,
	"encReactionMessage":                         true,
	"pollUpdateMessage":                          true,
	"editedMessage":                              true,
	"secretEncryptedMessage":                     true,
	"keepInChatMessage":                          true,
	"pinInChatMessage":                           true,
}

func hasVisibleContent(msg *waProto.Message) bool {
	if msg == nil {
		return false
	}
	visible := false
	msg.ProtoReflect().Range(func(field protoreflect.FieldDescriptor, _ protoreflect.Value) bool {
		visible = !invisibleFields[field.Name()]
		return !visible
	})
	return visible
}

// trackMessage updates the unread state for a live message. Writing in a chat reads it.
func trackMessage(client *whatsmeow.Client, store *MessageStore, msg *events.Message, logger waLog.Logger) {
	var err error
	if countsAsUnread(msg) {
		err = store.AddUnread(msg.Info.Chat.String(), msg.Info.ID, msg.Info.Timestamp)
	} else if msg.Info.IsFromMe && isVisibleMessage(msg) {
		err = markChatRead(client, store, msg.Info.Chat, msg.Info.Timestamp)
	}
	if err != nil {
		logger.Warnf("Failed to update unread state: %v", err)
	}
}

func markChatRead(client *whatsmeow.Client, store *MessageStore, chat types.JID, ts time.Time) error {
	for _, jid := range chatAliases(client, chat) {
		if err := store.MarkRead(jid, ts); err != nil {
			return err
		}
	}
	return nil
}

// handleReceipt marks messages as read when the user's other devices read them. Receipts from other
// people, about messages we sent, are ignored.
func handleReceipt(client *whatsmeow.Client, store *MessageStore, evt *events.Receipt, logger waLog.Logger) {
	if !evt.IsFromMe || (evt.Type != types.ReceiptTypeRead && evt.Type != types.ReceiptTypeReadSelf) {
		return
	}
	ts, known, err := store.newestOf(chatAliases(client, evt.Chat), evt.MessageIDs)
	if err == nil {
		if !known {
			ts = evt.Timestamp // a message we never stored: assume the chat was read up to now
		}
		err = markChatRead(client, store, evt.Chat, ts)
	}
	if err != nil {
		logger.Warnf("Failed to store read receipt: %v", err)
	}
}

// handleMarkChatAsRead follows "Mark as read" and "Mark as unread" on other devices.
func handleMarkChatAsRead(client *whatsmeow.Client, store *MessageStore, evt *events.MarkChatAsRead, logger waLog.Logger) {
	var err error
	if evt.Action.GetRead() {
		ts := evt.Timestamp
		if last := evt.Action.GetMessageRange().GetLastMessageTimestamp(); last > 0 {
			ts = time.Unix(last, 0)
		}
		err = markChatRead(client, store, evt.JID, ts)
	} else {
		for _, jid := range chatAliases(client, evt.JID) {
			if err = store.MarkUnread(jid); err != nil {
				break
			}
		}
	}
	if err != nil {
		logger.Warnf("Failed to store read state: %v", err)
	}
}

// trackHistory takes over the unread count of a conversation in a pairing history sync.
func trackHistory(store *MessageStore, syncType waHistorySync.HistorySync_HistorySyncType, chatJID string,
	conversation *waHistorySync.Conversation, newest time.Time) error {
	switch syncType {
	case waHistorySync.HistorySync_INITIAL_BOOTSTRAP, waHistorySync.HistorySync_RECENT, waHistorySync.HistorySync_FULL:
	default:
		return nil // on-demand syncs return old messages, not the current state
	}
	if err := store.SetUnreadSnapshot(chatJID, conversation.GetUnreadCount(), conversation.GetMarkedAsUnread(), newest); err != nil {
		return fmt.Errorf("failed to store unread count: %w", err)
	}
	return nil
}
