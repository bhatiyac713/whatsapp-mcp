package main

import (
	"context"
	"database/sql"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	waProto "go.mau.fi/whatsmeow/binary/proto"
	"go.mau.fi/whatsmeow/proto/waAdv"
	"go.mau.fi/whatsmeow/proto/waHistorySync"
	"go.mau.fi/whatsmeow/proto/waSyncAction"
	"go.mau.fi/whatsmeow/store/sqlstore"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	waLog "go.mau.fi/whatsmeow/util/log"
	"google.golang.org/protobuf/proto"
)

// All names and numbers are made up.
var (
	me     = types.NewJID("15550000000", types.DefaultUserServer)
	friend = types.NewJID("15550000001", types.DefaultUserServer)
	hidden = types.NewJID("900000000000001", types.HiddenUserServer) // friend's LID
	group  = types.NewJID("120363000000000001", types.GroupServer)
	t0     = time.Unix(1700000000, 0)
	nolog  = waLog.Noop
)

func at(sec int) time.Time { return t0.Add(time.Duration(sec) * time.Second) }

func testEnv(t *testing.T) (*whatsmeow.Client, *MessageStore) {
	t.Helper()
	old := storeDir
	storeDir = t.TempDir()
	t.Cleanup(func() { storeDir = old })
	ctx := context.Background()
	container, err := sqlstore.New(ctx, "sqlite3", "file:"+storeDir+"/whatsapp.db?_foreign_keys=on", nolog)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { container.Close() })
	device := container.NewDevice()
	device.ID = &me
	device.Account = &waAdv.ADVSignedDeviceIdentity{Details: []byte{1}, AccountSignature: make([]byte, 64),
		AccountSignatureKey: make([]byte, 32), DeviceSignature: make([]byte, 64)}
	if err := device.Save(ctx); err != nil {
		t.Fatal(err)
	}
	if err := device.LIDs.PutLIDMapping(ctx, hidden, friend); err != nil {
		t.Fatal(err)
	}
	store, err := NewMessageStore()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { store.Close() })
	return whatsmeow.NewClient(device, nolog), store
}

func text(s string) *waProto.Message { return &waProto.Message{Conversation: proto.String(s)} }

func incoming(client *whatsmeow.Client, store *MessageStore, chat types.JID, id string, sec int, msg *waProto.Message) {
	receive(client, store, chat, id, sec, msg, false)
}

func receive(client *whatsmeow.Client, store *MessageStore, chat types.JID, id string, sec int, msg *waProto.Message, fromMe bool) {
	evt := &events.Message{Message: msg}
	evt.Info.ID, evt.Info.Timestamp = id, at(sec)
	evt.Info.Chat, evt.Info.Sender, evt.Info.IsFromMe = chat, friend, fromMe
	if fromMe {
		evt.Info.Sender = me
	}
	handleMessage(client, store, evt, nolog)
}

func read(client *whatsmeow.Client, store *MessageStore, chat types.JID, sec int, ids ...string) {
	evt := &events.Receipt{MessageIDs: ids, Timestamp: at(sec), Type: types.ReceiptTypeRead}
	evt.Chat, evt.Sender, evt.IsFromMe = chat, me, true
	handleReceipt(client, store, evt, nolog)
}

func wantUnread(t *testing.T, store *MessageStore, chat types.JID, want int, wantMarked bool) {
	t.Helper()
	var got int
	var marked bool
	err := store.db.QueryRow(`SELECT unread_base + (SELECT COUNT(*) FROM unread_messages WHERE chat_jid = jid),
		marked_unread FROM chats WHERE jid = ?`, chat.String()).Scan(&got, &marked)
	if err != nil {
		t.Fatal(err)
	}
	if got != want || marked != wantMarked {
		t.Errorf("unread = %d (marked %v), want %d (marked %v)", got, marked, want, wantMarked)
	}
}

func TestUnreadCountsIncomingAndClearsOnRead(t *testing.T) {
	client, store := testEnv(t)
	incoming(client, store, friend, "a", 1, text("one"))
	incoming(client, store, friend, "b", 2, &waProto.Message{StickerMessage: &waProto.StickerMessage{}})
	incoming(client, store, friend, "c", 3, text("three"))
	incoming(client, store, friend, "c", 3, text("three")) // redelivered
	wantUnread(t, store, friend, 3, false)

	read(client, store, friend, 10, "a", "b") // only part of the chat
	wantUnread(t, store, friend, 1, false)
	read(client, store, friend, 11, "c")
	wantUnread(t, store, friend, 0, false)
	incoming(client, store, friend, "c", 3, text("three")) // redelivered after it was read
	incoming(client, store, friend, "a2", 0, text("late")) // older than what was read
	wantUnread(t, store, friend, 0, false)
	incoming(client, store, friend, "d", 12, text("four"))
	wantUnread(t, store, friend, 1, false)
}

func TestReceiptUnderTheOtherIDAndForUnknownMessage(t *testing.T) {
	client, store := testEnv(t)
	incoming(client, store, friend, "a", 1, text("one"))
	read(client, store, hidden, 5, "a")
	wantUnread(t, store, friend, 0, false)
	incoming(client, store, hidden, "b", 6, text("two"))
	read(client, store, friend, 7, "never-stored")
	wantUnread(t, store, hidden, 0, false)
}

func TestOtherPeoplesReceiptsAreIgnored(t *testing.T) {
	client, store := testEnv(t)
	incoming(client, store, group, "a", 1, text("one"))
	evt := &events.Receipt{MessageIDs: []string{"a"}, Timestamp: at(5), Type: types.ReceiptTypeRead}
	evt.Chat, evt.Sender = group, friend
	handleReceipt(client, store, evt, nolog)
	evt.IsFromMe, evt.Type = true, types.ReceiptTypeDelivered
	handleReceipt(client, store, evt, nolog)
	wantUnread(t, store, group, 1, false)
}

func TestReactionsDontCountAndReplyingReads(t *testing.T) {
	client, store := testEnv(t)
	incoming(client, store, group, "a", 1, text("one"))
	incoming(client, store, group, "r", 2, &waProto.Message{ReactionMessage: &waProto.ReactionMessage{}})
	incoming(client, store, group, "k", 3, &waProto.Message{SenderKeyDistributionMessage: &waProto.SenderKeyDistributionMessage{}})
	wantUnread(t, store, group, 1, false)
	receive(client, store, group, "mine", 4, text("reply"), true)
	wantUnread(t, store, group, 0, false)
	incoming(client, store, types.StatusBroadcastJID, "s", 5, text("status"))
	wantUnread(t, store, types.StatusBroadcastJID, 0, false)
}

func TestMarkChatAsReadAndUnread(t *testing.T) {
	client, store := testEnv(t)
	incoming(client, store, friend, "a", 1, text("one"))
	mark := func(read bool, last int64) {
		handleMarkChatAsRead(client, store, &events.MarkChatAsRead{JID: friend, Timestamp: at(20),
			Action: &waSyncAction.MarkChatAsReadAction{Read: proto.Bool(read),
				MessageRange: &waSyncAction.SyncActionMessageRange{LastMessageTimestamp: proto.Int64(last)}}}, nolog)
	}
	incoming(client, store, friend, "b", 5, text("two"))
	mark(true, at(1).Unix()) // "b" arrived after the messages this covers
	wantUnread(t, store, friend, 1, false)
	mark(true, 0)
	wantUnread(t, store, friend, 0, false)
	mark(false, 0)
	wantUnread(t, store, friend, 0, true)
	mark(true, 0)
	wantUnread(t, store, friend, 0, false)
}

func TestHistorySyncCount(t *testing.T) {
	client, store := testEnv(t)
	sync := func(kind waHistorySync.HistorySync_HistorySyncType, sec int, unread uint32) {
		handleHistorySync(client, store, &events.HistorySync{Data: &waHistorySync.HistorySync{
			SyncType: kind.Enum(),
			Conversations: []*waHistorySync.Conversation{{
				ID: proto.String(friend.String()), UnreadCount: proto.Uint32(unread),
				Messages: []*waHistorySync.HistorySyncMsg{{Message: historyMessage("h", sec)}},
			}}}}, nolog)
	}
	sync(waHistorySync.HistorySync_INITIAL_BOOTSTRAP, 10, 7)
	wantUnread(t, store, friend, 7, false)
	incoming(client, store, friend, "a", 11, text("one"))
	wantUnread(t, store, friend, 8, false)
	sync(waHistorySync.HistorySync_FULL, 5, 7) // older chunk of the same chat
	wantUnread(t, store, friend, 8, false)
	read(client, store, friend, 12, "a")
	wantUnread(t, store, friend, 0, false)
	sync(waHistorySync.HistorySync_ON_DEMAND, 30, 7)
	wantUnread(t, store, friend, 0, false)
}

func historyMessage(id string, sec int) *waProto.WebMessageInfo {
	return &waProto.WebMessageInfo{
		Key:              &waProto.MessageKey{ID: proto.String(id), FromMe: proto.Bool(false)},
		MessageTimestamp: proto.Uint64(uint64(at(sec).Unix())),
		Message:          text("history"),
	}
}

func TestMigratesExistingDatabase(t *testing.T) {
	_, store := testEnv(t)
	for _, stmt := range []string{
		"DROP TABLE unread_messages",
		"ALTER TABLE chats DROP COLUMN unread_base",
		"ALTER TABLE chats DROP COLUMN counted_up_to",
		"ALTER TABLE chats DROP COLUMN marked_unread",
		"INSERT INTO chats (jid, name) VALUES ('" + friend.String() + "', 'Old')",
	} {
		if _, err := store.db.Exec(stmt); err != nil {
			t.Fatal(err)
		}
	}
	for range 2 { // the second start finds the columns in place
		again, err := NewMessageStore()
		if err != nil {
			t.Fatal(err)
		}
		again.Close()
	}
	wantUnread(t, store, friend, 0, false)
}

func TestUnnamedDirectChatIsNotNamedAfterMe(t *testing.T) {
	client, store := testEnv(t)
	receive(client, store, friend, "mine", 1, text("hi"), true)
	var name string
	if err := store.db.QueryRow("SELECT name FROM chats WHERE jid = ?", friend.String()).Scan(&name); err != nil {
		t.Fatal(err)
	}
	if name != friend.User {
		t.Errorf("name = %q, want %q", name, friend.User)
	}
}

// The MCP server (contact_names.py) reads these whatsmeow tables directly. If an update of
// whatsmeow changes them, this fails instead of names silently turning into IDs.
func TestContactTablesTheMCPServerReads(t *testing.T) {
	client, _ := testEnv(t)
	ctx := context.Background()
	if _, _, err := client.Store.Contacts.PutPushName(ctx, friend, "Friend Example"); err != nil {
		t.Fatal(err)
	}
	db, err := sql.Open("sqlite3", "file:"+storeDir+"/whatsapp.db?mode=ro")
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	var push, first, business sql.NullString
	err = db.QueryRow(`SELECT push_name, first_name, business_name FROM whatsmeow_contacts
		WHERE their_jid = ? AND COALESCE(full_name, '') = ''`, friend.String()).Scan(&push, &first, &business)
	if err != nil || push.String != "Friend Example" {
		t.Errorf("push name = %q, %v", push.String, err)
	}
	var pn string
	err = db.QueryRow("SELECT pn FROM whatsmeow_lid_map WHERE lid = ?", hidden.User).Scan(&pn)
	if err != nil || pn != friend.User {
		t.Errorf("pn = %q, %v", pn, err)
	}
}
