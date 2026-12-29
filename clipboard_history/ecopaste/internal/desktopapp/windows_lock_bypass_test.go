//go:build windows

package desktopapp

import (
	"context"
	"errors"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"

	nativewindows "github.com/ayangweb/EcoPaste/internal/native/windows"
	"github.com/ayangweb/EcoPaste/internal/presentation"
	"github.com/ayangweb/EcoPaste/internal/sourceapp"
	"github.com/nsgo-dev/nsgo/nsgotest"
)

func TestWindowsBackupAndSettingsFailClosedWhenPersonalDataLocked(t *testing.T) {
	env := newWindowsBackupTestEnv(t)
	seedBackupText(t, env, "private-secret-clip")

	var unlocked atomic.Bool
	leaseCheck := func() *nativewindows.PersonalLease {
		if !unlocked.Load() {
			return nil
		}
		return &nativewindows.PersonalLease{Generation: 1, Until: time.Now().Add(time.Hour).Unix()}
	}
	env.backup.leaseCheck = leaseCheck

	ctx := t.Context()
	outPath := filepath.Join(t.TempDir(), "should-not-write.ecopastebak")
	env.app.SaveFile = func(nsgotest.FileSave) string { return outPath }

	// Locked: all backup and data-dir operations must fail closed without touching files or dialogs.
	if _, err := env.backup.Export(ctx, presentation.BackupModePlain, ""); !errors.Is(err, nativewindows.ErrPersonalDataLocked) {
		t.Fatalf("locked Export err = %v, want ErrPersonalDataLocked", err)
	}
	if len(env.app.Saves) != 0 {
		t.Fatalf("locked Export opened %d save dialogs, want 0", len(env.app.Saves))
	}
	if _, err := env.backup.Import(ctx, outPath, "", presentation.BackupImportMerge); !errors.Is(err, nativewindows.ErrPersonalDataLocked) {
		t.Fatalf("locked Import err = %v, want ErrPersonalDataLocked", err)
	}
	if _, err := env.backup.Inspect(outPath); !errors.Is(err, nativewindows.ErrPersonalDataLocked) {
		t.Fatalf("locked Inspect err = %v, want ErrPersonalDataLocked", err)
	}
	if err := env.backup.ChangeDataDir(ctx, t.TempDir()); !errors.Is(err, nativewindows.ErrPersonalDataLocked) {
		t.Fatalf("locked ChangeDataDir err = %v, want ErrPersonalDataLocked", err)
	}
	if err := env.backup.RestoreDefaultDataDir(ctx); !errors.Is(err, nativewindows.ErrPersonalDataLocked) {
		t.Fatalf("locked RestoreDefaultDataDir err = %v, want ErrPersonalDataLocked", err)
	}
	if env.backup.CanRestore() {
		t.Fatal("locked CanRestore = true, want false")
	}

	// Settings private accessors must fail closed when locked and succeed when unlocked.
	var openedDataDir, openedLogs, copiedDiag, setModeCalls int
	config := &desktopSettings{
		store:             env.store,
		dataDir:           func() string { return env.paths.Root },
		canRestoreDataDir: func() bool { return true },
		listApps: func() []presentation.SettingsApp {
			return []presentation.SettingsApp{{ID: "notepad.exe", Name: "Notepad"}}
		},
		setAppMode: func(context.Context, string, string, sourceapp.Mode) error {
			setModeCalls++
			return nil
		},
		copyDiagnostics: func() error {
			copiedDiag++
			return nil
		},
		openDataDir: func() error {
			openedDataDir++
			return nil
		},
		openLogs: func() error {
			openedLogs++
			return nil
		},
	}
	wrapPersonalSettingsAccess(config, leaseCheck)

	loadedLocked := config.Load()
	if loadedLocked.DataDir != "" {
		t.Fatalf("locked Load().DataDir = %q, want empty", loadedLocked.DataDir)
	}
	if loadedLocked.CanRestoreDataDir {
		t.Fatal("locked Load().CanRestoreDataDir = true, want false")
	}
	if len(loadedLocked.Apps) != 0 {
		t.Fatalf("locked Load().Apps = %+v, want nil/empty", loadedLocked.Apps)
	}
	if err := config.OpenDataDir(); !errors.Is(err, nativewindows.ErrPersonalDataLocked) {
		t.Fatalf("locked OpenDataDir err = %v, want ErrPersonalDataLocked", err)
	}
	if err := config.OpenLogs(); !errors.Is(err, nativewindows.ErrPersonalDataLocked) {
		t.Fatalf("locked OpenLogs err = %v, want ErrPersonalDataLocked", err)
	}
	if err := config.CopyDiagnostics(); !errors.Is(err, nativewindows.ErrPersonalDataLocked) {
		t.Fatalf("locked CopyDiagnostics err = %v, want ErrPersonalDataLocked", err)
	}
	if err := config.Apply(presentation.SourceAppModePath, presentation.SettingsAppSelection{
		ID: "notepad.exe", Name: "Notepad", Mode: sourceapp.ModeBlockCapture,
	}); !errors.Is(err, nativewindows.ErrPersonalDataLocked) {
		t.Fatalf("locked setAppMode err = %v, want ErrPersonalDataLocked", err)
	}
	if openedDataDir != 0 || openedLogs != 0 || copiedDiag != 0 || setModeCalls != 0 {
		t.Fatalf("locked actions still ran: dataDir=%d logs=%d diag=%d appMode=%d", openedDataDir, openedLogs, copiedDiag, setModeCalls)
	}

	// Unlock: settings callbacks and backup export succeed normally.
	unlocked.Store(true)
	loadedUnlocked := config.Load()
	if loadedUnlocked.DataDir != env.paths.Root {
		t.Fatalf("unlocked Load().DataDir = %q, want %q", loadedUnlocked.DataDir, env.paths.Root)
	}
	if len(loadedUnlocked.Apps) != 1 {
		t.Fatalf("unlocked Load().Apps = %+v, want 1 item", loadedUnlocked.Apps)
	}
	if err := config.OpenDataDir(); err != nil {
		t.Fatalf("unlocked OpenDataDir: %v", err)
	}
	if err := config.OpenLogs(); err != nil {
		t.Fatalf("unlocked OpenLogs: %v", err)
	}
	if err := config.CopyDiagnostics(); err != nil {
		t.Fatalf("unlocked CopyDiagnostics: %v", err)
	}
	if err := config.Apply(presentation.SourceAppModePath, presentation.SettingsAppSelection{
		ID: "notepad.exe", Name: "Notepad", Mode: sourceapp.ModeBlockCapture,
	}); err != nil {
		t.Fatalf("unlocked setAppMode: %v", err)
	}
	if openedDataDir != 1 || openedLogs != 1 || copiedDiag != 1 || setModeCalls != 1 {
		t.Fatalf("unlocked actions counts = (%d,%d,%d,%d), want all 1", openedDataDir, openedLogs, copiedDiag, setModeCalls)
	}
}

func TestWindowsPersonalLockFiresOnUnlockedExactlyOnce(t *testing.T) {
	var unlocked atomic.Bool
	var onUnlockedCalls atomic.Int32
	done := make(chan struct{}, 2)

	lock := newWindowsPersonalLock(
		func() *nativewindows.PersonalLease {
			if !unlocked.Load() {
				return nil
			}
			return &nativewindows.PersonalLease{Generation: 2, Until: time.Now().Add(time.Hour).Unix()}
		},
		func(context.Context) error {
			unlocked.Store(true)
			return nil
		},
		func() {
			onUnlockedCalls.Add(1)
			select {
			case done <- struct{}{}:
			default:
			}
		},
	)
	t.Cleanup(lock.stop)

	if err := lock.Unlock(context.Background()); err != nil {
		t.Fatalf("Unlock: %v", err)
	}
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("onUnlocked was not called")
	}
	// Give any redundant goroutine a chance to execute if the bug existed.
	time.Sleep(50 * time.Millisecond)
	if got := onUnlockedCalls.Load(); got != 1 {
		t.Fatalf("onUnlocked calls = %d, want exactly 1", got)
	}
}
