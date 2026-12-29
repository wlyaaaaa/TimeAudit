//go:build windows

package desktopapp

import (
	"bytes"
	"context"
	"database/sql"
	"fmt"
	"image"
	"image/color"
	"image/png"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/ayangweb/EcoPaste/internal/database"
	"github.com/ayangweb/EcoPaste/internal/storage"
	_ "modernc.org/sqlite"
)

func createSyntheticTimeAuditDB(t *testing.T, path string) []byte {
	t.Helper()
	db, err := sql.Open("sqlite", path)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()

	schema := `
CREATE TABLE blobs (
    blob_id TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL UNIQUE,
    content_text TEXT NOT NULL,
    utf8_bytes INTEGER NOT NULL,
    created_at_utc TEXT NOT NULL
);
CREATE TABLE events (
    event_id TEXT PRIMARY KEY,
    observed_at_utc TEXT NOT NULL,
    event_kind TEXT NOT NULL,
    observation_kind TEXT,
    payload_type TEXT,
    blob_id TEXT REFERENCES blobs(blob_id)
);
CREATE TABLE clipboard_images (
    event_id TEXT PRIMARY KEY,
    observed_at_utc TEXT NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    thumbnail BLOB NOT NULL,
    png BLOB NOT NULL
);
CREATE TABLE clipboard_pins (
    event_id TEXT PRIMARY KEY,
    pinned_at TEXT NOT NULL
);`
	if _, err := db.Exec(schema); err != nil {
		t.Fatal(err)
	}

	insertText := func(eventID, observedAt, obsKind, payloadType, text, sha string, pinnedAt string) {
		blobID := "sha256:" + sha
		if _, err := db.Exec(`INSERT OR IGNORE INTO blobs VALUES(?,?,?,?,?)`, blobID, sha, text, len(text), observedAt); err != nil {
			t.Fatal(err)
		}
		if _, err := db.Exec(`INSERT INTO events VALUES(?,?,?,?,?,?)`, eventID, observedAt, "observation", obsKind, payloadType, blobID); err != nil {
			t.Fatal(err)
		}
		if pinnedAt != "" {
			if _, err := db.Exec(`INSERT INTO clipboard_pins VALUES(?,?)`, eventID, pinnedAt); err != nil {
				t.Fatal(err)
			}
		}
	}

	insertText("evt_1", "2026-12-20T08:00:00.000000Z", "copy", "text", "置顶历史记录：重要会议纪要", "sha_pinned", "2026-12-28T10:00:00.000000Z")
	insertText("evt_2", "2026-12-28T09:00:00.000000Z", "copy", "url", "https://example.org/project", "sha_url", "")
	insertText("evt_3", "2026-12-28T09:05:00.000000Z", "copy", "text", "V7@qM2!nR8#pL5$z", "sha_secret", "")
	insertText("evt_4", "2026-12-28T09:06:00.000000Z", "history_restore", "text", "不应该重复导入的恢复记录", "sha_restore", "")

	var pngBuf bytes.Buffer
	img := image.NewNRGBA(image.Rect(0, 0, 6, 4))
	img.SetNRGBA(2, 2, color.NRGBA{R: 0, G: 0xA6, B: 0x50, A: 255})
	if err := png.Encode(&pngBuf, img); err != nil {
		t.Fatal(err)
	}
	pngBytes := pngBuf.Bytes()
	if _, err := db.Exec(`INSERT INTO clipboard_images VALUES(?,?,?,?,?,?)`,
		"evt_img_1", "2026-12-28T09:10:00.000000Z", 6, 4, pngBytes, pngBytes); err != nil {
		t.Fatal(err)
	}
	if _, err := db.Exec(`INSERT INTO clipboard_pins VALUES(?,?)`, "evt_img_1", "2026-12-28T09:15:00.000000Z"); err != nil {
		t.Fatal(err)
	}
	return pngBytes
}

func TestFirstRunSeedFromTimeAuditSQLiteReadOnly(t *testing.T) {
	t.Setenv("ECOPASTE_SKIP_SEED", "")
	root := t.TempDir()
	legacyPath := filepath.Join(root, "clipboard_history.sqlite3")
	wantPNG := createSyntheticTimeAuditDB(t, legacyPath)
	legacyBefore, err := os.ReadFile(legacyPath)
	if err != nil {
		t.Fatal(err)
	}

	paths, err := storage.Resolve(filepath.Join(root, "ecopaste"), storage.Dev)
	if err != nil {
		t.Fatal(err)
	}
	db, err := database.Open(filepath.Join(paths.DB, "clipboard.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	images := storage.NewImageStore(paths.Resources)

	unlocked := false
	signaled := 0
	runner := &legacySeedRunner{
		paths:   paths,
		db:      db,
		images:  images,
		isLease: func() bool { return unlocked },
		onSeed:  func() { signaled++ },
	}

	// While locked: must not seed or write marker.
	ctx := context.Background()
	if count, err := runner.MaybeSeed(ctx); err != nil || count != 0 {
		t.Fatalf("locked MaybeSeed = (%d, %v), want (0, nil)", count, err)
	}
	if _, err := os.Stat(filepath.Join(paths.State, legacySeedMarkerName)); !os.IsNotExist(err) {
		t.Fatal("locked MaybeSeed wrote seed marker prematurely")
	}

	// After unlock: imports pinned text + URL + pinned PNG, skips secret + history_restore.
	unlocked = true
	count, err := runner.MaybeSeed(ctx)
	if err != nil {
		t.Fatalf("unlocked MaybeSeed: %v", err)
	}
	if count != 3 {
		t.Fatalf("seeded count = %d, want 3 (pinned text + url + pinned image)", count)
	}
	if signaled != 1 {
		t.Fatalf("onSeed calls = %d, want 1", signaled)
	}

	page, err := db.Page(ctx, database.Query{Limit: 10})
	if err != nil {
		t.Fatal(err)
	}
	if page.Total != 3 {
		t.Fatalf("dest DB total = %d, want 3", page.Total)
	}

	var foundPinnedText, foundURL, foundPinnedImage bool
	for _, row := range page.Items {
		full, err := db.FindByID(ctx, row.ID)
		if err != nil || full == nil {
			t.Fatalf("FindByID(%s): %v", row.ID, err)
		}
		switch full.Kind {
		case database.KindText:
			if full.Content == "置顶历史记录：重要会议纪要" {
				foundPinnedText = true
				if !full.IsPinned {
					t.Error("pinned text lost pinned flag")
				}
				if full.CreatedAt.UTC().Format(time.RFC3339) != "2026-12-20T08:00:00Z" {
					t.Errorf("pinned text timestamp = %s", full.CreatedAt.UTC().Format(time.RFC3339))
				}
			}
			if full.Content == "https://example.org/project" {
				foundURL = true
				if full.SubKind == nil || *full.SubKind != database.SubURL {
					t.Errorf("url item subkind = %v, want url", full.SubKind)
				}
			}
		case database.KindImage:
			foundPinnedImage = true
			if !full.IsPinned {
				t.Error("pinned image lost pinned flag")
			}
			gotPNG, err := images.Read(full.Content)
			if err != nil {
				t.Fatalf("read seeded image: %v", err)
			}
			if !bytes.Equal(gotPNG, wantPNG) {
				t.Fatal("seeded PNG bytes do not match source")
			}
		}
	}
	if !foundPinnedText || !foundURL || !foundPinnedImage {
		t.Fatalf("missing seeded items: pinnedText=%v url=%v pinnedImage=%v", foundPinnedText, foundURL, foundPinnedImage)
	}

	// Source SQLite must remain byte-for-byte untouched.
	legacyAfter, err := os.ReadFile(legacyPath)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(legacyBefore, legacyAfter) {
		t.Fatal("legacy clipboard_history.sqlite3 was modified during read-only seed")
	}

	// Second call must be a no-op (marker guard).
	if count2, err := runner.MaybeSeed(ctx); err != nil || count2 != 0 {
		t.Fatalf("second MaybeSeed = (%d, %v), want (0, nil)", count2, err)
	}
}

func TestFirstRunSeedRunsAfterLockedCopyAndPrioritizesPinnedImages(t *testing.T) {
	t.Setenv("ECOPASTE_SKIP_SEED", "")
	root := t.TempDir()
	legacyPath := filepath.Join(root, "clipboard_history.sqlite3")

	src, err := sql.Open("sqlite", legacyPath)
	if err != nil {
		t.Fatal(err)
	}
	schema := `
CREATE TABLE blobs (
    blob_id TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL UNIQUE,
    content_text TEXT NOT NULL,
    utf8_bytes INTEGER NOT NULL,
    created_at_utc TEXT NOT NULL
);
CREATE TABLE events (
    event_id TEXT PRIMARY KEY,
    observed_at_utc TEXT NOT NULL,
    event_kind TEXT NOT NULL,
    observation_kind TEXT,
    payload_type TEXT,
    blob_id TEXT REFERENCES blobs(blob_id)
);
CREATE TABLE clipboard_images (
    event_id TEXT PRIMARY KEY,
    observed_at_utc TEXT NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    thumbnail BLOB NOT NULL,
    png BLOB NOT NULL
);
CREATE TABLE clipboard_pins (
    event_id TEXT PRIMARY KEY,
    pinned_at TEXT NOT NULL
);`
	if _, err := src.Exec(schema); err != nil {
		t.Fatal(err)
	}
	makePNG := func(r, g, b uint8) []byte {
		var buf bytes.Buffer
		img := image.NewNRGBA(image.Rect(0, 0, 4, 4))
		img.SetNRGBA(1, 1, color.NRGBA{R: r, G: g, B: b, A: 255})
		if err := png.Encode(&buf, img); err != nil {
			t.Fatal(err)
		}
		return buf.Bytes()
	}

	// Insert an old pinned image + 65 newer unpinned images so an unprioritized
	// LIMIT 60 image query would miss the pinned image.
	pinnedPNG := makePNG(0, 0xA6, 0x50)
	if _, err := src.Exec(`INSERT INTO clipboard_images VALUES(?,?,?,?,?,?)`,
		"evt_pinned_old_img", "2026-01-01T00:00:00.000000Z", 4, 4, pinnedPNG, pinnedPNG); err != nil {
		t.Fatal(err)
	}
	if _, err := src.Exec(`INSERT INTO clipboard_pins VALUES(?,?)`,
		"evt_pinned_old_img", "2026-12-28T12:00:00.000000Z"); err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 65; i++ {
		ts := time.Date(2026, 12, 20, 0, i, 0, 0, time.UTC).Format(time.RFC3339Nano)
		imgBytes := makePNG(uint8(i+1), uint8(200-i), 42)
		if _, err := src.Exec(`INSERT INTO clipboard_images VALUES(?,?,?,?,?,?)`,
			fmt.Sprintf("evt_recent_img_%02d", i), ts, 4, 4, imgBytes, imgBytes); err != nil {
			t.Fatal(err)
		}
	}
	if err := src.Close(); err != nil {
		t.Fatal(err)
	}

	paths, err := storage.Resolve(filepath.Join(root, "ecopaste"), storage.Prod)
	if err != nil {
		t.Fatal(err)
	}
	db, err := database.Open(filepath.Join(paths.DB, "clipboard.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	images := storage.NewImageStore(paths.Resources)

	// Simulate an item copied while personal data was still locked.
	ctx := context.Background()
	fresh := "锁定期间复制的新内容"
	freshSize := int64(len(fresh))
	if _, _, err := db.Upsert(ctx, &database.Item{
		Kind:        database.KindText,
		Content:     fresh,
		ContentHash: database.Hash(database.KindText, fresh),
		SearchText:  &fresh,
		Size:        &freshSize,
		CreatedAt:   time.Now().UTC(),
		UpdatedAt:   time.Now().UTC(),
	}); err != nil {
		t.Fatal(err)
	}

	lockCount := 0
	unlockCount := 0
	runner := &legacySeedRunner{
		paths:   paths,
		db:      db,
		images:  images,
		isLease: func() bool { return true },
		lockData: func() func() {
			lockCount++
			return func() { unlockCount++ }
		},
	}

	count, err := runner.MaybeSeed(ctx)
	if err != nil {
		t.Fatalf("MaybeSeed after locked copy: %v", err)
	}
	if count != legacySeedMaxItems {
		t.Fatalf("seeded count = %d, want %d", count, legacySeedMaxItems)
	}
	if lockCount != 1 || unlockCount != 1 {
		t.Fatalf("lockData calls = (%d, %d), want (1, 1)", lockCount, unlockCount)
	}

	page, err := db.Page(ctx, database.Query{Limit: 100})
	if err != nil {
		t.Fatal(err)
	}
	if page.Total != legacySeedMaxItems+1 {
		t.Fatalf("dest DB total = %d, want %d (fresh + 60 seeded)", page.Total, legacySeedMaxItems+1)
	}

	foundPinnedOldImg := false
	foundFresh := false
	for _, row := range page.Items {
		full, err := db.FindByID(ctx, row.ID)
		if err != nil || full == nil {
			t.Fatal(err)
		}
		if full.Kind == database.KindText && full.Content == fresh {
			foundFresh = true
		}
		if full.Kind == database.KindImage && full.IsPinned {
			data, err := images.Read(full.Content)
			if err == nil && bytes.Equal(data, pinnedPNG) {
				foundPinnedOldImg = true
			}
		}
	}
	if !foundFresh {
		t.Fatal("freshly captured locked-period item was lost")
	}
	if !foundPinnedOldImg {
		t.Fatal("older pinned legacy image was not prioritized during seed")
	}
}
