//go:build windows

package desktopapp

import (
	"context"
	"sync"
	"sync/atomic"
	"time"

	nativewindows "github.com/ayangweb/EcoPaste/internal/native/windows"
	"github.com/ayangweb/EcoPaste/internal/presentation"
	"github.com/ayangweb/EcoPaste/internal/sourceapp"
)

const personalLockPollInterval = time.Second

type windowsPersonalLock struct {
	readLease    func() *nativewindows.PersonalLease
	launchUnlock func(context.Context) error
	onUnlocked   func()
	updates      chan struct{}
	lastUnlocked atomic.Bool

	cancel context.CancelFunc
	once   sync.Once
}

func newWindowsPersonalLock(
	readLease func() *nativewindows.PersonalLease,
	launchUnlock func(context.Context) error,
	onUnlocked func(),
) *windowsPersonalLock {
	if readLease == nil {
		readLease = nativewindows.ReadPersonalLease
	}
	if launchUnlock == nil {
		launchUnlock = nativewindows.LaunchPersonalUnlock
	}
	ctx, cancel := context.WithCancel(context.Background())
	l := &windowsPersonalLock{
		readLease:    readLease,
		launchUnlock: launchUnlock,
		onUnlocked:   onUnlocked,
		updates:      make(chan struct{}, 1),
		cancel:       cancel,
	}
	l.lastUnlocked.Store(readLease() != nil)
	go l.watch(ctx)
	return l
}

func (l *windowsPersonalLock) Unlocked() bool {
	if l == nil {
		return true
	}
	unlocked := l.readLease() != nil
	prev := l.lastUnlocked.Swap(unlocked)
	if unlocked && !prev && l.onUnlocked != nil {
		go l.onUnlocked()
	}
	return unlocked
}

func (l *windowsPersonalLock) Unlock(ctx context.Context) error {
	if l == nil {
		return nil
	}
	if l.Unlocked() {
		return nil
	}
	err := l.launchUnlock(ctx)
	_ = l.Unlocked()
	l.notify()
	return err
}

func guardPersonalAction(leaseCheck func() *nativewindows.PersonalLease, fn func() error) func() error {
	return func() error {
		if leaseCheck != nil && leaseCheck() == nil {
			return nativewindows.ErrPersonalDataLocked
		}
		if fn == nil {
			return nil
		}
		return fn()
	}
}

func wrapPersonalSettingsAccess(config *desktopSettings, leaseCheck func() *nativewindows.PersonalLease) {
	if config == nil || leaseCheck == nil {
		return
	}
	if orig := config.dataDir; orig != nil {
		config.dataDir = func() string {
			if leaseCheck() == nil {
				return ""
			}
			return orig()
		}
	}
	if orig := config.canRestoreDataDir; orig != nil {
		config.canRestoreDataDir = func() bool {
			if leaseCheck() == nil {
				return false
			}
			return orig()
		}
	}
	if orig := config.listApps; orig != nil {
		config.listApps = func() []presentation.SettingsApp {
			if leaseCheck() == nil {
				return nil
			}
			return orig()
		}
	}
	if orig := config.setAppMode; orig != nil {
		config.setAppMode = func(ctx context.Context, id, name string, mode sourceapp.Mode) error {
			if leaseCheck() == nil {
				return nativewindows.ErrPersonalDataLocked
			}
			return orig(ctx, id, name, mode)
		}
	}
	if orig := config.copyDiagnostics; orig != nil {
		config.copyDiagnostics = guardPersonalAction(leaseCheck, orig)
	}
	if orig := config.openDataDir; orig != nil {
		config.openDataDir = guardPersonalAction(leaseCheck, orig)
	}
	if orig := config.openLogs; orig != nil {
		config.openLogs = guardPersonalAction(leaseCheck, orig)
	}
}

func (l *windowsPersonalLock) Updates() <-chan struct{} {
	if l == nil {
		return nil
	}
	return l.updates
}

func (l *windowsPersonalLock) notify() {
	select {
	case l.updates <- struct{}{}:
	default:
	}
}

func (l *windowsPersonalLock) watch(ctx context.Context) {
	ticker := time.NewTicker(personalLockPollInterval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			unlocked := l.readLease() != nil
			prev := l.lastUnlocked.Swap(unlocked)
			if unlocked != prev {
				if unlocked && l.onUnlocked != nil {
					go l.onUnlocked()
				}
				l.notify()
			}
		}
	}
}

func (l *windowsPersonalLock) stop() {
	if l == nil {
		return
	}
	l.once.Do(func() {
		if l.cancel != nil {
			l.cancel()
		}
	})
}
