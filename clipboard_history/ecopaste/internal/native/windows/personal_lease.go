//go:build windows

package windows

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"os"
	"os/exec"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
	"unsafe"
)

const (
	defaultPersonalStatePath  = `E:\Data\PCConfig\SecretBroker\personal-environment-state.json`
	defaultPwshPath           = `C:\Program Files\PowerShell\7\pwsh.exe`
	defaultSecretBrokerScript = `C:\ProgramData\PCConfig\AuthorityHost\tools\Invoke-SecretBroker.ps1`
	fileTimeEpochOffset       = 116444736000000000
	fileTimeTicksPerSecond    = 10000000
	systemTimeOfDayInfoClass  = 3
	createNoWindowFlag        = 0x08000000
)

// ErrPersonalDataLocked indicates that personal data access is currently locked
// or the active lease expired / changed.
var ErrPersonalDataLocked = errors.New("个人资料已锁定")

// ErrPersonalUnlockInFlight indicates a verification window is already open.
var ErrPersonalUnlockInFlight = errors.New("正在等待解锁验证")

var (
	ntQuerySystemInformation   = ntdll.NewProc("NtQuerySystemInformation")
	queryPerformanceCounter    = kernel32.NewProc("QueryPerformanceCounter")
	queryPerformanceFrequency  = kernel32.NewProc("QueryPerformanceFrequency")
	personalBootUnixOnce       sync.Once
	personalBootUnixValue      int64
	personalLeaseCacheMu       sync.Mutex
	personalLeaseCachePath     string
	personalLeaseCacheBoot     int64
	personalLeaseCacheRaw      string
	personalLeaseCacheParsed   *PersonalLease
	personalUnlockInFlightFlag atomic.Bool

	personalHashPattern = regexp.MustCompile(`^[0-9a-f]{64}$`)
	personalIDPattern   = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$`)
)

// PersonalLease mirrors TimeAudit QuickData.cs:Lease and PCConfig's
// personal_environment.py v9 state validator. Parsing is cached per raw JSON
// payload, while Active() is evaluated fresh against wall + monotonic clocks
// on every check.
type PersonalLease struct {
	Generation int64
	Until      int64

	issuedUnix    int64
	issuedTickMs  int64
	expiresTickMs int64
}

// Same reports whether other represents the exact same unlocked lease.
func (l *PersonalLease) Same(other *PersonalLease) bool {
	if l == nil || other == nil {
		return false
	}
	return l.Generation == other.Generation && l.Until == other.Until
}

// Active reports whether l is currently valid against nowUnix (UTC seconds) and
// tickMs (monotonic milliseconds from QueryPerformanceCounter).
func (l *PersonalLease) Active(nowUnix, tickMs int64) bool {
	if l == nil || tickMs <= 0 {
		return false
	}
	return l.issuedUnix <= nowUnix && nowUnix < l.Until &&
		l.issuedTickMs <= tickMs && tickMs < l.expiresTickMs
}

// PersonalStatePath returns the fixed v9 personal-environment state file path.
func PersonalStatePath() string {
	return defaultPersonalStatePath
}

// SystemBootUnix returns the Windows boot timestamp in UTC Unix seconds via
// NtQuerySystemInformation(SystemTimeOfDayInformation), matching QuickData.cs.
func SystemBootUnix() int64 {
	personalBootUnixOnce.Do(func() {
		var data [6]int64
		status, _, _ := ntQuerySystemInformation.Call(
			systemTimeOfDayInfoClass,
			uintptr(unsafe.Pointer(&data[0])),
			unsafe.Sizeof(data),
			0,
		)
		if int32(status) >= 0 {
			personalBootUnixValue = (data[0] - data[4] - fileTimeEpochOffset) / fileTimeTicksPerSecond
		}
	})
	return personalBootUnixValue
}

func qpcToMillis(qpc, freq int64) int64 {
	if qpc < 0 || freq <= 0 {
		return 0
	}
	return (qpc/freq)*1000 + ((qpc%freq)*1000)/freq
}

// MonotonicTickMs returns monotonic milliseconds via QueryPerformanceCounter /
// QueryPerformanceFrequency, matching Python's time.monotonic_ns() // 1_000_000
// on Windows. Fails closed returning 0 if either Win32 call fails or freq <= 0.
func MonotonicTickMs() int64 {
	var freq, qpc int64
	r1, _, _ := queryPerformanceFrequency.Call(uintptr(unsafe.Pointer(&freq)))
	if r1 == 0 || freq <= 0 {
		return 0
	}
	r2, _, _ := queryPerformanceCounter.Call(uintptr(unsafe.Pointer(&qpc)))
	if r2 == 0 || qpc < 0 {
		return 0
	}
	return qpcToMillis(qpc, freq)
}

// ReadPersonalLease validates the current personal-data lease. It returns nil
// whenever the state is locked, expired, missing, malformed, or belongs to a
// different boot.
func ReadPersonalLease() *PersonalLease {
	return ReadPersonalLeaseFrom(PersonalStatePath(), SystemBootUnix(), time.Now().UTC().Unix(), MonotonicTickMs())
}

// ReadPersonalLeaseFrom reads and validates path against explicit clocks.
func ReadPersonalLeaseFrom(path string, bootUnix, nowUnix, tickMs int64) *PersonalLease {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	raw := string(data)
	personalLeaseCacheMu.Lock()
	var lease *PersonalLease
	if path == personalLeaseCachePath && bootUnix == personalLeaseCacheBoot && raw == personalLeaseCacheRaw {
		lease = personalLeaseCacheParsed
	} else {
		parsed, parseErr := ParsePersonalLease(data, bootUnix)
		personalLeaseCachePath = path
		personalLeaseCacheBoot = bootUnix
		personalLeaseCacheRaw = raw
		if parseErr == nil {
			personalLeaseCacheParsed = parsed
			lease = parsed
		} else {
			personalLeaseCacheParsed = nil
		}
	}
	personalLeaseCacheMu.Unlock()
	if lease != nil && lease.Active(nowUnix, tickMs) {
		return lease
	}
	return nil
}

// ParsePersonalLease strictly validates a pcconfig.personal-environment-state.v9
// JSON payload and returns the unlocked lease when valid.
func ParsePersonalLease(data []byte, systemBootUnix int64) (*PersonalLease, error) {
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.UseNumber()
	var raw any
	if err := dec.Decode(&raw); err != nil {
		return nil, err
	}
	// Reject trailing tokens.
	if err := dec.Decode(&struct{}{}); err != io.EOF {
		return nil, errors.New("trailing json content")
	}
	root, ok := raw.(map[string]any)
	if !ok || len(root) != 9 {
		return nil, errors.New("invalid root object")
	}
	schema, ok := root["schema"].(string)
	if !ok || schema != "pcconfig.personal-environment-state.v9" {
		return nil, errors.New("invalid schema")
	}
	phase, ok := root["phase"].(string)
	if !ok || phase != "unlocked" {
		return nil, ErrPersonalDataLocked
	}
	generation, ok := jsonNonNegInt(root, "generation")
	if !ok {
		return nil, errors.New("invalid generation")
	}
	defaultMinutes, ok := jsonNonNegInt(root, "default_minutes")
	if !ok || defaultMinutes < 30 || defaultMinutes > 4320 {
		return nil, errors.New("invalid default_minutes")
	}
	if _, ok := jsonNonNegInt(root, "updated_unix"); !ok {
		return nil, errors.New("invalid updated_unix")
	}
	storageObj, ok := root["storage"].(map[string]any)
	if !ok || !validatePersonalStorage(storageObj, generation) {
		return nil, errors.New("invalid storage")
	}
	if !validateLockHashes(root["lock_event_hashes"]) {
		return nil, errors.New("invalid lock_event_hashes")
	}
	if !validateVerificationRequests(root["verification_requests"]) {
		return nil, errors.New("invalid verification_requests")
	}
	grant, ok := root["grant"].(map[string]any)
	if !ok || len(grant) != 6 {
		return nil, errors.New("invalid grant")
	}
	boot, ok1 := jsonNonNegInt(grant, "boot_unix")
	issued, ok2 := jsonNonNegInt(grant, "issued_unix")
	expires, ok3 := jsonNonNegInt(grant, "expires_unix")
	issuedTick, ok4 := jsonNonNegInt(grant, "issued_tick_ms")
	expiresTick, ok5 := jsonNonNegInt(grant, "expires_tick_ms")
	verHash, ok6 := grant["verification_hash"].(string)
	if !ok1 || !ok2 || !ok3 || !ok4 || !ok5 || !ok6 {
		return nil, errors.New("invalid grant fields")
	}
	if systemBootUnix <= 0 || absInt64(boot-systemBootUnix) > 2 {
		return nil, errors.New("boot mismatch")
	}
	durationSec := expires - issued
	if issued < boot || durationSec < 1800 || durationSec > 259200 {
		return nil, errors.New("invalid grant window")
	}
	if expiresTick-issuedTick != durationSec*1000 {
		return nil, errors.New("tick window mismatch")
	}
	if verHash != "" && !personalHashPattern.MatchString(verHash) {
		return nil, errors.New("invalid verification_hash")
	}
	return &PersonalLease{
		Generation:    generation,
		Until:         expires,
		issuedUnix:    issued,
		issuedTickMs:  issuedTick,
		expiresTickMs: expiresTick,
	}, nil
}

func validatePersonalStorage(s map[string]any, generation int64) bool {
	if len(s) != 5 {
		return false
	}
	volumes, ok := s["volumes"].([]any)
	if !ok || len(volumes) > 2 {
		return false
	}
	required, ok := s["required"].(bool)
	if !ok || required != (len(volumes) > 0) {
		return false
	}
	reason, ok := s["reason"].(string)
	if !ok || len([]rune(reason)) > 160 {
		return false
	}
	identity, ok := s["identity"].(string)
	if !ok {
		return false
	}
	if len(volumes) == 0 {
		if identity != "" {
			return false
		}
	} else if !personalIDPattern.MatchString(identity) {
		return false
	}
	status, ok := s["status"].(string)
	if !ok {
		return false
	}

	seenIDs := make(map[string]struct{}, len(volumes))
	seenIdentities := make(map[string]struct{}, len(volumes))
	seenRoots := make(map[string]struct{}, 5)
	states := make(map[string]struct{}, len(volumes))
	for _, entry := range volumes {
		v, ok := entry.(map[string]any)
		if !ok || len(v) != 7 {
			return false
		}
		vid, ok1 := v["id"].(string)
		vident, ok2 := v["identity"].(string)
		vstatus, ok3 := v["status"].(string)
		vreason, ok4 := v["reason"].(string)
		obsGen, ok5 := jsonNonNegInt(v, "observed_generation")
		_, ok6 := jsonNonNegInt(v, "observed_unix")
		vroots, ok7 := v["roots"].([]any)
		if !ok1 || !ok2 || !ok3 || !ok4 || !ok5 || !ok6 || !ok7 {
			return false
		}
		if !personalIDPattern.MatchString(vid) || !personalIDPattern.MatchString(vident) {
			return false
		}
		if _, dup := seenIDs[vid]; dup {
			return false
		}
		seenIDs[vid] = struct{}{}
		if _, dup := seenIdentities[vident]; dup {
			return false
		}
		seenIdentities[vident] = struct{}{}
		if !isValidVolumeStatus(vstatus) || len([]rune(vreason)) > 160 || obsGen > generation {
			return false
		}
		states[vstatus] = struct{}{}
		for _, r := range vroots {
			rootName, ok := r.(string)
			if !ok || !isValidStorageRoot(rootName) {
				return false
			}
			if _, dup := seenRoots[rootName]; dup {
				return false
			}
			seenRoots[rootName] = struct{}{}
		}
	}
	expectedStatus := expectedAggregateStorageStatus(states)
	return status == expectedStatus
}

func expectedAggregateStorageStatus(states map[string]struct{}) string {
	if len(states) == 0 {
		return "not_required"
	}
	if len(states) == 1 {
		for only := range states {
			return only
		}
	}
	if _, hasError := states["error"]; hasError {
		return "error"
	}
	if _, hasBusy := states["busy"]; hasBusy {
		return "busy"
	}
	return "partial"
}

func isValidVolumeStatus(status string) bool {
	switch status {
	case "unknown", "closed", "opening", "ready", "closing", "busy", "error":
		return true
	default:
		return false
	}
}

func isValidStorageRoot(root string) bool {
	switch root {
	case "pictures", "videos", "music", "media", "personal_data":
		return true
	default:
		return false
	}
}

func validateLockHashes(raw any) bool {
	items, ok := raw.([]any)
	if !ok {
		return false
	}
	seen := make(map[string]struct{}, len(items))
	for _, item := range items {
		h, ok := item.(string)
		if !ok || !personalHashPattern.MatchString(h) {
			return false
		}
		if _, dup := seen[h]; dup {
			return false
		}
		seen[h] = struct{}{}
	}
	return true
}

func validateVerificationRequests(raw any) bool {
	items, ok := raw.([]any)
	if !ok || len(items) > 128 {
		return false
	}
	seen := make(map[string]struct{}, len(items))
	for _, item := range items {
		r, ok := item.(map[string]any)
		if !ok || len(r) != 7 {
			return false
		}
		reqHash, ok1 := r["request_hash"].(string)
		rootHash, ok2 := r["root_task_hash"].(string)
		promptHash, ok3 := r["prompt_hash"].(string)
		_, ok4 := jsonNonNegInt(r, "generation")
		visibleMs, ok5 := jsonNonNegInt(r, "visible_unix_ms")
		deadlineMs, ok6 := jsonNonNegInt(r, "deadline_unix_ms")
		outcome, ok7 := r["outcome"].(string)
		if !ok1 || !ok2 || !ok3 || !ok4 || !ok5 || !ok6 || !ok7 {
			return false
		}
		if !personalHashPattern.MatchString(reqHash) ||
			!personalHashPattern.MatchString(rootHash) ||
			!personalHashPattern.MatchString(promptHash) {
			return false
		}
		if _, dup := seen[reqHash]; dup {
			return false
		}
		seen[reqHash] = struct{}{}
		if deadlineMs-visibleMs != 300000 || !isValidVerificationOutcome(outcome) {
			return false
		}
	}
	return true
}

func isValidVerificationOutcome(outcome string) bool {
	switch outcome {
	case "pending", "completed", "cancelled", "timed_out", "superseded":
		return true
	default:
		return false
	}
}

func jsonNonNegInt(m map[string]any, key string) (int64, bool) {
	raw, exists := m[key]
	if !exists {
		return 0, false
	}
	num, ok := raw.(json.Number)
	if !ok {
		return 0, false
	}
	text := num.String()
	if strings.ContainsAny(text, ".eE+-") {
		return 0, false
	}
	val, err := strconv.ParseInt(text, 10, 64)
	if err != nil || val < 0 {
		return 0, false
	}
	return val, true
}

func absInt64(v int64) int64 {
	if v < 0 {
		return -v
	}
	return v
}

// LaunchPersonalUnlock starts the PCConfig SecretBroker 4-in-1 personal
// environment verification prompt matching QuickActions.cs:Bridge.Verify().
func LaunchPersonalUnlock(ctx context.Context) error {
	if ReadPersonalLease() != nil {
		return nil
	}
	if !personalUnlockInFlightFlag.CompareAndSwap(false, true) {
		return ErrPersonalUnlockInFlight
	}
	defer personalUnlockInFlightFlag.Store(false)

	runCtx, cancel := context.WithTimeout(ctx, 360*time.Second)
	defer cancel()

	pwsh := defaultPwshPath
	if _, err := os.Stat(pwsh); err != nil {
		pwsh = "pwsh"
	}
	args := []string{
		"-NoProfile",
		"-Sta",
		"-File", defaultSecretBrokerScript,
		"-Action", "VerifyPersonalEnvironment",
		"-RootTaskId", "timeaudit-clipboard-" + randomHex16(),
		"-PromptId", randomHex16(),
		"-Json",
	}
	cmd := exec.CommandContext(runCtx, pwsh, args...)
	cmd.SysProcAttr = &syscall.SysProcAttr{
		HideWindow:    true,
		CreationFlags: createNoWindowFlag,
	}
	if err := cmd.Run(); err != nil {
		return err
	}
	return nil
}

func randomHex16() string {
	var buf [16]byte
	if _, err := rand.Read(buf[:]); err != nil {
		return strconv.FormatInt(time.Now().UnixNano(), 16)
	}
	return hex.EncodeToString(buf[:])
}
