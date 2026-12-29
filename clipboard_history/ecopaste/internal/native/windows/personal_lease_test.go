//go:build windows

package windows

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func syntheticV9State(phase string, bootUnix, issuedUnix, expiresUnix, issuedTickMs, expiresTickMs int64) map[string]any {
	state := map[string]any{
		"schema":                "pcconfig.personal-environment-state.v9",
		"phase":                 phase,
		"generation":            int64(7),
		"default_minutes":       int64(480),
		"updated_unix":          issuedUnix,
		"lock_event_hashes":     []string{strings.Repeat("a", 64)},
		"verification_requests": []any{},
		"storage": map[string]any{
			"required": true,
			"identity": "vol-main",
			"status":   "ready",
			"reason":   "",
			"volumes": []any{
				map[string]any{
					"id":                  "vol-1",
					"identity":            "vol-main",
					"status":              "ready",
					"reason":              "",
					"observed_generation": int64(7),
					"observed_unix":       issuedUnix,
					"roots":               []string{"personal_data"},
				},
			},
		},
		"grant": nil,
	}
	if phase == "unlocked" {
		state["grant"] = map[string]any{
			"boot_unix":         bootUnix,
			"issued_unix":       issuedUnix,
			"expires_unix":      expiresUnix,
			"issued_tick_ms":    issuedTickMs,
			"expires_tick_ms":   expiresTickMs,
			"verification_hash": strings.Repeat("b", 64),
		}
	}
	return state
}

func writeStateJSON(t *testing.T, dir, name string, payload any) string {
	t.Helper()
	data, err := json.Marshal(payload)
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(dir, name)
	if err := os.WriteFile(path, data, 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestPersonalLeaseValidation(t *testing.T) {
	const (
		bootUnix   int64 = 1_700_000_000
		issuedUnix int64 = 1_700_001_000
		windowSec  int64 = 3600
		expires    int64 = issuedUnix + windowSec
		issuedTick int64 = 1_000_000
		expireTick int64 = issuedTick + windowSec*1000
	)
	dir := t.TempDir()

	validPath := writeStateJSON(t, dir, "unlocked.json", syntheticV9State("unlocked", bootUnix, issuedUnix, expires, issuedTick, expireTick))
	lease := ReadPersonalLeaseFrom(validPath, bootUnix, issuedUnix+100, issuedTick+100_000)
	if lease == nil {
		t.Fatal("valid v9 unlocked lease was rejected")
	}
	if lease.Generation != 7 || lease.Until != expires {
		t.Fatalf("lease = %+v, want generation=7 until=%d", lease, expires)
	}

	// Boot tolerance of +-2s must pass; >2s must fail.
	if got := ReadPersonalLeaseFrom(validPath, bootUnix+2, issuedUnix+100, issuedTick+100_000); got == nil {
		t.Fatal("boot skew of 2s should be accepted")
	}
	if got := ReadPersonalLeaseFrom(validPath, bootUnix+3, issuedUnix+100, issuedTick+100_000); got != nil {
		t.Fatalf("boot skew of 3s was accepted: %+v", got)
	}

	// Wall clock expired or before issued must fail.
	if got := ReadPersonalLeaseFrom(validPath, bootUnix, expires, issuedTick+100_000); got != nil {
		t.Fatalf("expired wall clock lease was accepted: %+v", got)
	}
	if got := ReadPersonalLeaseFrom(validPath, bootUnix, issuedUnix-1, issuedTick+100_000); got != nil {
		t.Fatalf("pre-issued wall clock lease was accepted: %+v", got)
	}

	// Monotonic clock expired or before issued must fail.
	if got := ReadPersonalLeaseFrom(validPath, bootUnix, issuedUnix+100, expireTick); got != nil {
		t.Fatalf("expired monotonic clock lease was accepted: %+v", got)
	}
	if got := ReadPersonalLeaseFrom(validPath, bootUnix, issuedUnix+100, issuedTick-1); got != nil {
		t.Fatalf("pre-issued monotonic clock lease was accepted: %+v", got)
	}

	// Locked phase must fail.
	lockedPath := writeStateJSON(t, dir, "locked.json", syntheticV9State("locked", bootUnix, issuedUnix, expires, issuedTick, expireTick))
	if got := ReadPersonalLeaseFrom(lockedPath, bootUnix, issuedUnix+100, issuedTick+100_000); got != nil {
		t.Fatalf("locked state returned lease: %+v", got)
	}

	// Wrong schema must fail.
	badSchema := syntheticV9State("unlocked", bootUnix, issuedUnix, expires, issuedTick, expireTick)
	badSchema["schema"] = "pcconfig.personal-environment-state.v8"
	badSchemaPath := writeStateJSON(t, dir, "bad_schema.json", badSchema)
	if got := ReadPersonalLeaseFrom(badSchemaPath, bootUnix, issuedUnix+100, issuedTick+100_000); got != nil {
		t.Fatalf("wrong schema returned lease: %+v", got)
	}

	// Extra unexpected root key must fail.
	extraKey := syntheticV9State("unlocked", bootUnix, issuedUnix, expires, issuedTick, expireTick)
	extraKey["extra"] = true
	extraPath := writeStateJSON(t, dir, "extra.json", extraKey)
	if got := ReadPersonalLeaseFrom(extraPath, bootUnix, issuedUnix+100, issuedTick+100_000); got != nil {
		t.Fatalf("extra root field returned lease: %+v", got)
	}

	// Malformed JSON must fail.
	malformedPath := filepath.Join(dir, "malformed.json")
	if err := os.WriteFile(malformedPath, []byte(`{"schema":`), 0o600); err != nil {
		t.Fatal(err)
	}
	if got := ReadPersonalLeaseFrom(malformedPath, bootUnix, issuedUnix+100, issuedTick+100_000); got != nil {
		t.Fatalf("malformed JSON returned lease: %+v", got)
	}
}

func TestPersonalLeaseIgnoresEnvBackdoors(t *testing.T) {
	t.Setenv("PERSONALOS_PERSONAL_STATE_PATH", filepath.Join(t.TempDir(), "forged.json"))
	t.Setenv("ECOPASTE_DISABLE_LEASE_GATE", "1")
	if got := PersonalStatePath(); got != defaultPersonalStatePath {
		t.Fatalf("PersonalStatePath() = %q, want fixed %q", got, defaultPersonalStatePath)
	}
	// A zero monotonic tick (failed QPC) must fail closed even for an otherwise valid lease.
	const (
		bootUnix   int64 = 1_700_000_000
		issuedUnix int64 = 1_700_001_000
		windowSec  int64 = 3600
		expires    int64 = issuedUnix + windowSec
	)
	dir := t.TempDir()
	zeroTickPath := writeStateJSON(t, dir, "zero_tick.json", syntheticV9State("unlocked", bootUnix, issuedUnix, expires, 0, windowSec*1000))
	if got := ReadPersonalLeaseFrom(zeroTickPath, bootUnix, issuedUnix+100, 0); got != nil {
		t.Fatalf("zero monotonic tick should fail closed, got %+v", got)
	}
}

func TestMonotonicTickMsUsesOverflowSafeQPC(t *testing.T) {
	if got := MonotonicTickMs(); got <= 0 {
		t.Fatalf("MonotonicTickMs() = %d, want > 0", got)
	}
	// 10 MHz QPC at ~100 years uptime (~3.15e16 ticks) must not overflow.
	const freq10MHz int64 = 10_000_000
	const secs100Years int64 = 100 * 365 * 86400
	qpc := secs100Years*freq10MHz + 4_567_890
	want := secs100Years*1000 + 456
	if got := qpcToMillis(qpc, freq10MHz); got != want {
		t.Fatalf("qpcToMillis(%d, %d) = %d, want %d", qpc, freq10MHz, got, want)
	}
	// Invalid inputs fail closed returning 0.
	if got := qpcToMillis(1000, 0); got != 0 {
		t.Fatalf("qpcToMillis(1000, 0) = %d, want 0", got)
	}
	if got := qpcToMillis(1000, -10); got != 0 {
		t.Fatalf("qpcToMillis(1000, -10) = %d, want 0", got)
	}
	if got := qpcToMillis(-1, freq10MHz); got != 0 {
		t.Fatalf("qpcToMillis(-1, freq) = %d, want 0", got)
	}
}
