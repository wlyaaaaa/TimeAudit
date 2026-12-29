//go:build windows

package windows

import (
	"encoding/binary"
	"errors"
	"time"
	"unsafe"

	"github.com/ayangweb/EcoPaste/internal/i18n"
)

var (
	sendInputProc             = user32.NewProc("SendInput")
	getAsyncKeyStateKeystroke = user32.NewProc("GetAsyncKeyState")
)

const (
	inputKeyboard  = 1
	keyeventfKeyUp = 0x0002

	vkShift   = 0x10
	vkControl = 0x11
	vkMenu    = 0x12
	vkLWin    = 0x5B
	vkRWin    = 0x5C
	vkV       = 0x56

	modifierReleaseTimeout      = 350 * time.Millisecond
	modifierReleasePollInterval = 10 * time.Millisecond
)

var pasteBlockingModifiers = [...]uint16{vkControl, vkMenu, vkShift, vkLWin, vkRWin}
var pasteUnsafeModifiers = [...]uint16{vkMenu, vkLWin, vkRWin}

// ErrPasteModifiersHeld is returned when Alt or Win remains physically held
// after the modifier-release wait window, so injecting Ctrl+V would re-trigger
// Ctrl+Alt+V or Win+V instead of pasting.
var ErrPasteModifiersHeld = errors.New("修饰键未松开，已取消自动粘贴")

func asyncKeyDown(vk uint16) bool {
	state, _, _ := getAsyncKeyStateKeystroke.Call(uintptr(vk))
	return state&0x8000 != 0
}

func modifiersDown(isKeyDown func(uint16) bool) bool {
	for _, vk := range pasteBlockingModifiers {
		if isKeyDown(vk) {
			return true
		}
	}
	return false
}

func unsafePasteModifiersDown(isKeyDown func(uint16) bool) bool {
	for _, vk := range pasteUnsafeModifiers {
		if isKeyDown(vk) {
			return true
		}
	}
	return false
}

// waitForModifiersReleased polls physical modifier keys until all of
// Ctrl/Alt/Shift/LWin/RWin are released or maxWait elapses so lingering
// hotkey modifiers never corrupt the injected Ctrl+V.
func waitForModifiersReleased(
	maxWait, poll time.Duration,
	isKeyDown func(uint16) bool,
	sleep func(time.Duration),
	now func() time.Time,
) bool {
	if !modifiersDown(isKeyDown) {
		return true
	}
	if maxWait <= 0 {
		return false
	}
	if poll <= 0 {
		poll = modifierReleasePollInterval
	}
	deadline := now().Add(maxWait)
	for {
		remaining := deadline.Sub(now())
		if remaining <= 0 {
			return !modifiersDown(isKeyDown)
		}
		step := poll
		if remaining < step {
			step = remaining
		}
		sleep(step)
		if !modifiersDown(isKeyDown) {
			return true
		}
	}
}

func sendPasteWith(
	maxWait, poll time.Duration,
	isKeyDown func(uint16) bool,
	sleep func(time.Duration),
	now func() time.Time,
	inject func([]byte) error,
) error {
	if !waitForModifiersReleased(maxWait, poll, isKeyDown, sleep, now) && unsafePasteModifiersDown(isKeyDown) {
		return ErrPasteModifiersHeld
	}
	inputs := pasteInputs()
	if len(inputs) == 0 {
		return i18n.Error(i18n.ErrorPasteEvent)
	}
	return inject(inputs)
}

func injectPasteInputs(inputs []byte) error {
	size := inputSize()
	count := len(inputs) / size
	result, _, _ := sendInputProc.Call(
		uintptr(count),
		uintptr(unsafe.Pointer(&inputs[0])),
		uintptr(size),
	)
	if int(result) != count {
		return errors.New(i18n.T(i18n.ErrorPasteEvent))
	}
	return nil
}

// SendPaste waits briefly for physical modifiers to be released and injects
// Ctrl+V into the foreground application. Fails closed if Alt or Win remains
// held after the wait window.
func SendPaste() error {
	return sendPasteWith(
		modifierReleaseTimeout,
		modifierReleasePollInterval,
		asyncKeyDown,
		time.Sleep,
		time.Now,
		injectPasteInputs,
	)
}

func inputSize() int {
	if unsafe.Sizeof(uintptr(0)) == 8 {
		return 40
	}
	return 28
}

// pasteInputs builds Ctrl down, V down, V up, Ctrl up INPUT records.
func pasteInputs() []byte {
	events := []struct {
		vk    uint16
		flags uint32
	}{
		{vkControl, 0},
		{vkV, 0},
		{vkV, keyeventfKeyUp},
		{vkControl, keyeventfKeyUp},
	}
	size := inputSize()
	buf := make([]byte, size*len(events))
	unionOffset := 4
	if size == 40 {
		unionOffset = 8
	}
	for i, event := range events {
		record := buf[i*size : (i+1)*size]
		binary.LittleEndian.PutUint32(record[0:4], inputKeyboard)
		binary.LittleEndian.PutUint16(record[unionOffset:unionOffset+2], event.vk)
		binary.LittleEndian.PutUint32(record[unionOffset+4:unionOffset+8], event.flags)
	}
	return buf
}
