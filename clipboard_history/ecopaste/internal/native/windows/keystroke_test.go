//go:build windows

package windows

import (
	"encoding/binary"
	"errors"
	"os"
	"strings"
	"testing"
	"time"
	"unsafe"
)

func TestWaitForModifiersReleased(t *testing.T) {
	t.Run("returns immediately when no modifier is held", func(t *testing.T) {
		slept := 0
		now := time.Unix(1000, 0)
		ok := waitForModifiersReleased(
			modifierReleaseTimeout,
			modifierReleasePollInterval,
			func(uint16) bool { return false },
			func(d time.Duration) {
				slept++
				now = now.Add(d)
			},
			func() time.Time { return now },
		)
		if !ok || slept != 0 {
			t.Fatalf("ok=%v slept=%d, want true, 0", ok, slept)
		}
	})

	t.Run("waits until Alt and Ctrl release", func(t *testing.T) {
		polls := 0
		slept := time.Duration(0)
		now := time.Unix(1000, 0)
		ok := waitForModifiersReleased(
			modifierReleaseTimeout,
			modifierReleasePollInterval,
			func(vk uint16) bool {
				if vk == vkMenu && polls < 3 {
					return true
				}
				if vk == vkControl && polls < 2 {
					return true
				}
				return false
			},
			func(d time.Duration) {
				polls++
				slept += d
				now = now.Add(d)
			},
			func() time.Time { return now },
		)
		if !ok {
			t.Fatal("expected modifiers to be reported released")
		}
		if polls != 3 || slept != 30*time.Millisecond {
			t.Fatalf("polls=%d slept=%v, want 3, 30ms", polls, slept)
		}
	})

	t.Run("bounds wait at 350ms when a modifier stays down", func(t *testing.T) {
		for _, heldVK := range pasteBlockingModifiers {
			slept := time.Duration(0)
			now := time.Unix(1000, 0)
			ok := waitForModifiersReleased(
				modifierReleaseTimeout,
				modifierReleasePollInterval,
				func(vk uint16) bool { return vk == heldVK },
				func(d time.Duration) {
					slept += d
					now = now.Add(d)
				},
				func() time.Time { return now },
			)
			if ok {
				t.Fatalf("vk %#x stayed down but waitForModifiersReleased returned true", heldVK)
			}
			if slept != modifierReleaseTimeout {
				t.Fatalf("vk %#x slept %v, want %v", heldVK, slept, modifierReleaseTimeout)
			}
		}
	})
}

func TestSendPasteFailsSafeWhenAltOrWinRemainsHeld(t *testing.T) {
	for _, heldVK := range []uint16{vkMenu, vkLWin, vkRWin} {
		now := time.Unix(1000, 0)
		injected := false
		err := sendPasteWith(
			modifierReleaseTimeout,
			modifierReleasePollInterval,
			func(vk uint16) bool { return vk == heldVK },
			func(d time.Duration) { now = now.Add(d) },
			func() time.Time { return now },
			func([]byte) error {
				injected = true
				return nil
			},
		)
		if !errors.Is(err, ErrPasteModifiersHeld) {
			t.Fatalf("held vk %#x returned err=%v, want ErrPasteModifiersHeld", heldVK, err)
		}
		if injected {
			t.Fatalf("held vk %#x still injected Ctrl+V after timeout", heldVK)
		}
	}

	// Releasing Alt before the timeout succeeds and injects Ctrl+V.
	polls := 0
	now := time.Unix(1000, 0)
	injected := false
	err := sendPasteWith(
		modifierReleaseTimeout,
		modifierReleasePollInterval,
		func(vk uint16) bool { return vk == vkMenu && polls < 2 },
		func(d time.Duration) {
			polls++
			now = now.Add(d)
		},
		func() time.Time { return now },
		func(inputs []byte) error {
			injected = len(inputs) > 0
			return nil
		},
	)
	if err != nil || !injected {
		t.Fatalf("released Alt returned err=%v injected=%v, want nil, true", err, injected)
	}
}

func TestPasteInputLayout(t *testing.T) {
	buf := pasteInputs()
	size := inputSize()
	if size != 40 && size != 28 {
		t.Fatalf("unexpected INPUT size %d", size)
	}
	if unsafe.Sizeof(uintptr(0)) == 8 && size != 40 {
		t.Fatalf("64-bit INPUT size = %d, want 40", size)
	}
	if len(buf) != size*4 {
		t.Fatalf("paste inputs length = %d, want %d", len(buf), size*4)
	}
	unionOffset := 4
	if size == 40 {
		unionOffset = 8
	}
	want := []struct {
		vk    uint16
		flags uint32
	}{
		{vkControl, 0},
		{vkV, 0},
		{vkV, keyeventfKeyUp},
		{vkControl, keyeventfKeyUp},
	}
	for i, event := range want {
		record := buf[i*size : (i+1)*size]
		if typ := binary.LittleEndian.Uint32(record[0:4]); typ != inputKeyboard {
			t.Fatalf("event %d type = %d, want %d", i, typ, inputKeyboard)
		}
		if vk := binary.LittleEndian.Uint16(record[unionOffset : unionOffset+2]); vk != event.vk {
			t.Fatalf("event %d vk = %#x, want %#x", i, vk, event.vk)
		}
		if flags := binary.LittleEndian.Uint32(record[unionOffset+4 : unionOffset+8]); flags != event.flags {
			t.Fatalf("event %d flags = %#x, want %#x", i, flags, event.flags)
		}
	}
}

// TestSendPasteLive is opt-in because it injects a real Ctrl+V into whichever
// window is focused. Only run it with a disposable text field focused.
func TestSendPasteLive(t *testing.T) {
	if os.Getenv("ECOPASTE_KEYSTROKE_LIVE_TEST") != "1" {
		t.Skip("set ECOPASTE_KEYSTROKE_LIVE_TEST=1 with a disposable text field focused")
	}
	id, _ := ForegroundApp()
	lower := strings.ToLower(id)
	if !strings.Contains(lower, "pwsh") && !strings.Contains(lower, "powershell") {
		t.Skipf("foreground app %q is not the test host", id)
	}
	if err := SendPaste(); err != nil {
		t.Fatalf("SendPaste: %v", err)
	}
}
