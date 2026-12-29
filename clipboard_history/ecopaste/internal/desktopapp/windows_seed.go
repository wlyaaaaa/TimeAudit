//go:build windows

package desktopapp

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"log/slog"
	"net/url"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/ayangweb/EcoPaste/internal/atomicfile"
	"github.com/ayangweb/EcoPaste/internal/clipboard"
	"github.com/ayangweb/EcoPaste/internal/database"
	"github.com/ayangweb/EcoPaste/internal/storage"
	_ "modernc.org/sqlite"
)

const (
	legacySeedMarkerName = ".timeaudit-seed-v1.done"
	legacySeedMaxItems   = 60
)

type legacySeedRunner struct {
	mu       sync.Mutex
	paths    *storage.Paths
	db       *database.DB
	images   *storage.ImageStore
	isLease  func() bool
	lockData func() func()
	onSeed   func()
}

func (s *legacySeedRunner) MaybeSeed(ctx context.Context) (int, error) {
	if s == nil || s.paths == nil || s.db == nil || s.images == nil {
		return 0, nil
	}
	if os.Getenv("ECOPASTE_SKIP_SEED") == "1" {
		return 0, nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()

	marker := filepath.Join(s.paths.State, legacySeedMarkerName)
	if _, err := os.Stat(marker); err == nil {
		return 0, nil
	}
	// Do not touch the sibling personal SQLite DB or write the marker until the
	// personal lease is active so a locked first launch can still seed on unlock.
	if s.isLease != nil && !s.isLease() {
		return 0, nil
	}
	legacyPath := filepath.Join(filepath.Dir(s.paths.Base), "clipboard_history.sqlite3")
	if _, err := os.Stat(legacyPath); err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return 0, nil
		}
		return 0, err
	}
	// Rely on the one-shot marker + destDB.Upsert ContentHash deduplication
	// rather than checking existing.Total == 0, so items captured while locked
	// before first unlock never abort importing legacy history.
	var unlock func()
	if s.lockData != nil {
		unlock = s.lockData()
	}
	imported, err := seedFromTimeAuditSQLite(ctx, legacyPath, s.db, s.images, legacySeedMaxItems)
	if unlock != nil {
		unlock()
	}
	if err != nil {
		return 0, err
	}
	_ = writeSeedMarker(marker, imported)
	if imported > 0 && s.onSeed != nil {
		s.onSeed()
	}
	return imported, nil
}

func writeSeedMarker(path string, count int) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	body := fmt.Sprintf("seeded=%d\nat=%s\n", count, time.Now().UTC().Format(time.RFC3339))
	return atomicfile.WriteFile(path, []byte(body), 0o644)
}

type legacySeedCandidate struct {
	eventID     string
	kind        string // "text", "url", "file_paths", "image"
	text        string
	png         []byte
	pinned      bool
	pinnedAt    string
	observedAt  string
	contentHash string
}

// seedFromTimeAuditSQLite performs a non-destructive read-only import of up to
// maxItems latest items (prioritizing pinned items + most recent text and PNG
// images) from TimeAudit's sibling clipboard_history.sqlite3.
func seedFromTimeAuditSQLite(
	ctx context.Context,
	legacyPath string,
	destDB *database.DB,
	destImages *storage.ImageStore,
	maxItems int,
) (int, error) {
	if maxItems <= 0 {
		maxItems = legacySeedMaxItems
	}
	dsn := readOnlySQLiteURI(legacyPath) + "?mode=ro&immutable=0&_pragma=query_only(1)&_pragma=busy_timeout(3000)"
	src, err := sql.Open("sqlite", dsn)
	if err != nil {
		return 0, fmt.Errorf("open legacy clipboard sqlite: %w", err)
	}
	defer src.Close()
	src.SetMaxOpenConns(1)

	if err := src.PingContext(ctx); err != nil {
		return 0, fmt.Errorf("ping legacy clipboard sqlite: %w", err)
	}

	pins := loadLegacyPins(ctx, src)
	var candidates []legacySeedCandidate

	if hasLegacyTable(ctx, src, "events") && hasLegacyTable(ctx, src, "blobs") {
		textCandidates, err := loadLegacyTextCandidates(ctx, src, pins, maxItems)
		if err != nil {
			return 0, err
		}
		candidates = append(candidates, textCandidates...)
	}
	if hasLegacyTable(ctx, src, "clipboard_images") {
		imageCandidates, err := loadLegacyImageCandidates(ctx, src, pins, maxItems)
		if err != nil {
			return 0, err
		}
		candidates = append(candidates, imageCandidates...)
	}
	if len(candidates) == 0 {
		return 0, nil
	}

	// Sort: pinned first (by pinnedAt desc), then observedAt desc, eventID desc.
	sort.SliceStable(candidates, func(i, j int) bool {
		a, b := candidates[i], candidates[j]
		if a.pinned != b.pinned {
			return a.pinned
		}
		if a.pinned && a.pinnedAt != b.pinnedAt {
			return a.pinnedAt > b.pinnedAt
		}
		if a.observedAt != b.observedAt {
			return a.observedAt > b.observedAt
		}
		return a.eventID > b.eventID
	})

	// Deduplicate by content hash while keeping the highest-priority entry.
	seen := make(map[string]struct{}, maxItems)
	selected := make([]legacySeedCandidate, 0, min(len(candidates), maxItems))
	for _, c := range candidates {
		if c.contentHash != "" {
			if _, dup := seen[c.contentHash]; dup {
				continue
			}
			seen[c.contentHash] = struct{}{}
		}
		selected = append(selected, c)
		if len(selected) >= maxItems {
			break
		}
	}

	imported := 0
	// Insert oldest-to-newest so fallback ordering stays chronological while
	// preserving explicit CreatedAt / UpdatedAt timestamps.
	for i := len(selected) - 1; i >= 0; i-- {
		c := selected[i]
		ts := parseLegacyTimestamp(c.observedAt)
		var item *database.Item
		switch c.kind {
		case "image":
			stored, err := destImages.StorePNG(c.png)
			if err != nil {
				slog.Warn("skip unreadable legacy image during seed", "module", "desktopapp.seed", "event_id", c.eventID, "error", err)
				continue
			}
			item = &database.Item{
				Kind:        database.KindImage,
				Content:     stored.FileName,
				ContentHash: database.Hash(database.KindImage, stored.FileName),
				Size:        &stored.Size,
				Width:       &stored.Width,
				Height:      &stored.Height,
				IsPinned:    c.pinned,
				CreatedAt:   ts,
				UpdatedAt:   ts,
			}
		case "file_paths":
			content := strings.TrimSpace(c.text)
			if content == "" {
				continue
			}
			item = &database.Item{
				Kind:        database.KindFiles,
				Content:     content,
				ContentHash: database.Hash(database.KindFiles, content),
				IsPinned:    c.pinned,
				CreatedAt:   ts,
				UpdatedAt:   ts,
			}
		default:
			if c.text == "" || clipboard.ContainsSecret(c.text) {
				continue
			}
			size := int64(len(c.text))
			search := c.text
			summary := seedSummary(c.text)
			item = &database.Item{
				Kind:        database.KindText,
				Content:     c.text,
				ContentHash: database.Hash(database.KindText, c.text),
				SearchText:  &search,
				Summary:     summary,
				Size:        &size,
				IsPinned:    c.pinned,
				CreatedAt:   ts,
				UpdatedAt:   ts,
			}
			if sub, ok := clipboard.DetectTextSubKind(c.text); ok {
				item.SubKind = &sub
			}
		}
		if _, _, err := destDB.Upsert(ctx, item); err != nil {
			return imported, fmt.Errorf("seed clipboard item: %w", err)
		}
		imported++
	}
	return imported, nil
}

func readOnlySQLiteURI(path string) string {
	slash := filepath.ToSlash(path)
	if !strings.HasPrefix(slash, "/") {
		slash = "/" + slash
	}
	return (&url.URL{Scheme: "file", Path: slash}).String()
}

func hasLegacyTable(ctx context.Context, db *sql.DB, name string) bool {
	var found int
	err := db.QueryRowContext(ctx, "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", name).Scan(&found)
	return err == nil && found == 1
}

func loadLegacyPins(ctx context.Context, db *sql.DB) map[string]string {
	pins := make(map[string]string)
	if !hasLegacyTable(ctx, db, "clipboard_pins") {
		return pins
	}
	rows, err := db.QueryContext(ctx, "SELECT event_id, pinned_at FROM clipboard_pins")
	if err != nil {
		return pins
	}
	defer rows.Close()
	for rows.Next() {
		var id, at string
		if rows.Scan(&id, &at) == nil && id != "" {
			pins[id] = at
		}
	}
	return pins
}

func loadLegacyTextCandidates(ctx context.Context, db *sql.DB, pins map[string]string, maxItems int) ([]legacySeedCandidate, error) {
	var out []legacySeedCandidate
	seenEvents := make(map[string]struct{})
	appendRows := func(query string, args ...any) error {
		rows, err := db.QueryContext(ctx, query, args...)
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			var eventID, observedAt, payloadType, content, sha string
			if err := rows.Scan(&eventID, &observedAt, &payloadType, &content, &sha); err != nil {
				return err
			}
			if _, dup := seenEvents[eventID]; dup {
				continue
			}
			seenEvents[eventID] = struct{}{}
			if content == "" {
				continue
			}
			kind := payloadType
			if kind != "file_paths" && clipboard.ContainsSecret(content) {
				continue
			}
			pinnedAt, pinned := pins[eventID]
			hashKey := kind + ":" + sha
			if sha == "" {
				hashKey = kind + ":" + database.Hash(database.KindText, content)
			}
			out = append(out, legacySeedCandidate{
				eventID:     eventID,
				kind:        kind,
				text:        content,
				pinned:      pinned,
				pinnedAt:    pinnedAt,
				observedAt:  observedAt,
				contentHash: hashKey,
			})
		}
		return rows.Err()
	}

	if len(pins) > 0 && hasLegacyTable(ctx, db, "clipboard_pins") {
		if err := appendRows(`
			SELECT e.event_id, e.observed_at_utc, COALESCE(e.payload_type, 'text'), b.content_text, COALESCE(b.sha256, '')
			FROM clipboard_pins p
			JOIN events e ON e.event_id = p.event_id
			JOIN blobs b ON b.blob_id = e.blob_id
			WHERE e.event_kind = 'observation' AND COALESCE(e.observation_kind, '') <> 'history_restore'
			ORDER BY p.pinned_at DESC, e.observed_at_utc DESC
			LIMIT ?`, maxItems); err != nil {
			return nil, err
		}
	}
	// Fetch an over-sample so deduplication still yields up to maxItems unique entries.
	fetchLimit := maxItems * 3
	if fetchLimit < 60 {
		fetchLimit = 60
	}
	if err := appendRows(`
		SELECT e.event_id, e.observed_at_utc, COALESCE(e.payload_type, 'text'), b.content_text, COALESCE(b.sha256, '')
		FROM events e
		JOIN blobs b ON b.blob_id = e.blob_id
		WHERE e.event_kind = 'observation' AND COALESCE(e.observation_kind, '') <> 'history_restore'
		ORDER BY e.observed_at_utc DESC, e.event_id DESC
		LIMIT ?`, fetchLimit); err != nil {
		return nil, err
	}
	return out, nil
}

func loadLegacyImageCandidates(ctx context.Context, db *sql.DB, pins map[string]string, maxItems int) ([]legacySeedCandidate, error) {
	var out []legacySeedCandidate
	seenEvents := make(map[string]struct{})
	appendRows := func(query string, args ...any) error {
		rows, err := db.QueryContext(ctx, query, args...)
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			var eventID, observedAt string
			var pngBytes []byte
			if err := rows.Scan(&eventID, &observedAt, &pngBytes); err != nil {
				return err
			}
			if _, dup := seenEvents[eventID]; dup {
				continue
			}
			seenEvents[eventID] = struct{}{}
			if len(pngBytes) == 0 {
				continue
			}
			pinnedAt, pinned := pins[eventID]
			out = append(out, legacySeedCandidate{
				eventID:     eventID,
				kind:        "image",
				png:         pngBytes,
				pinned:      pinned,
				pinnedAt:    pinnedAt,
				observedAt:  observedAt,
				contentHash: "image:" + eventID,
			})
		}
		return rows.Err()
	}

	if len(pins) > 0 && hasLegacyTable(ctx, db, "clipboard_pins") {
		if err := appendRows(`
			SELECT i.event_id, i.observed_at_utc, i.png
			FROM clipboard_pins p
			JOIN clipboard_images i ON i.event_id = p.event_id
			ORDER BY p.pinned_at DESC, i.observed_at_utc DESC
			LIMIT ?`, maxItems); err != nil {
			return nil, err
		}
	}
	if err := appendRows(`
		SELECT event_id, observed_at_utc, png
		FROM clipboard_images
		ORDER BY observed_at_utc DESC, event_id DESC
		LIMIT ?`, maxItems); err != nil {
		return nil, err
	}
	return out, nil
}

func parseLegacyTimestamp(value string) time.Time {
	for _, layout := range []string{time.RFC3339Nano, time.RFC3339, "2006-01-02T15:04:05.999999Z"} {
		if ts, err := time.Parse(layout, strings.TrimSpace(value)); err == nil {
			return ts.UTC()
		}
	}
	return time.Now().UTC()
}

func seedSummary(text string) *string {
	trimmed := strings.TrimSpace(text)
	if trimmed == "" {
		trimmed = text
	}
	runes := []rune(trimmed)
	if len(runes) > clipboard.SummaryMaxChars {
		trimmed = string(runes[:clipboard.SummaryMaxChars])
	}
	return &trimmed
}
