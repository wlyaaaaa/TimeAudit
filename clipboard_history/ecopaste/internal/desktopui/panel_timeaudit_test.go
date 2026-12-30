package desktopui

import (
	"context"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/ayangweb/EcoPaste/internal/presentation"
	"github.com/nsgo-dev/nsgo/core"
	"github.com/nsgo-dev/nsgo/nsgotest"
)

type fakePersonalLock struct {
	unlocked atomic.Bool
	updates  chan struct{}
	unlockFn func(context.Context) error
}

func (l *fakePersonalLock) Unlocked() bool            { return l.unlocked.Load() }
func (l *fakePersonalLock) Updates() <-chan struct{}  { return l.updates }
func (l *fakePersonalLock) Unlock(ctx context.Context) error {
	if l.unlockFn != nil {
		return l.unlockFn(ctx)
	}
	l.unlocked.Store(true)
	return nil
}

type fakeTransfer struct {
	mu      sync.Mutex
	calls   []string
	result  TransferResult
	err     error
	onFetch func() TransferResult
}

func (f *fakeTransfer) SendToLaptop(_ context.Context, id string) (TransferResult, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.calls = append(f.calls, "laptop:"+id)
	return f.result, f.err
}

func (f *fakeTransfer) SendToPhone(_ context.Context, id string) (TransferResult, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.calls = append(f.calls, "phone:"+id)
	return f.result, f.err
}

func (f *fakeTransfer) FetchPhoneImage(_ context.Context) (TransferResult, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.calls = append(f.calls, "fetch")
	if f.onFetch != nil {
		return f.onFetch(), f.err
	}
	return f.result, f.err
}

func TestPanelPersonalLockClearsAndUnlocksCleanly(t *testing.T) {
	lock := &fakePersonalLock{updates: make(chan struct{}, 2)}
	lock.unlocked.Store(false)
	history := &fakeHistory{
		items: []presentation.HistoryItem{{ID: "secret-1", Kind: "text", Title: "私密剪贴板记录"}},
	}
	var settingsOpened atomic.Int32

	app := startPanel(t, Model{
		History:      history,
		PersonalLock: lock,
		OpenSettings: func() { settingsOpened.Add(1) },
	})
	app.WaitFor("id:panel-locked-overlay", 2*time.Second)
	app.WaitFor("id:panel-unlock-personal", 2*time.Second)
	if app.Exists("text:私密剪贴板记录") {
		t.Fatal("locked panel rendered private clipboard content")
	}

	// Toolbar actions, search input, and new-group button are disabled (NSGo rejects input),
	// and clicking the filter menu trigger must not open the filter popup while locked.
	for _, id := range []string{"history-search", "history-clear", "history-open-settings", "group-add"} {
		view := app.WaitFor("id:"+id, 2*time.Second)
		if !view.Props.Disabled {
			t.Fatalf("%s Props.Disabled = false while locked, want true", id)
		}
	}
	app.Press("id:history-filter")
	app.Settle()
	if settingsOpened.Load() != 0 {
		t.Fatalf("OpenSettings called %d times while locked, want 0", settingsOpened.Load())
	}
	if app.Exists("id:clear-confirm") {
		t.Fatal("clear confirmation opened while locked")
	}
	if app.Exists("id:group-name-input") {
		t.Fatal("new group prompt opened while locked")
	}
	if app.Exists("id:filter-text") {
		t.Fatal("filter menu opened while locked")
	}

	// Clicking unlock transitions to unlocked and reveals history.
	app.Press("id:panel-unlock-personal")
	app.WaitFor("text:私密剪贴板记录", 2*time.Second)
	if app.Exists("id:panel-locked-overlay") {
		t.Fatal("lock overlay remained visible after unlock")
	}

	// Open filter menu and shortcut help, then lock while open: overlays and rows must clear immediately.
	app.Press("id:history-filter")
	app.WaitFor("id:filter-text", 2*time.Second)
	lock.unlocked.Store(false)
	lock.updates <- struct{}{}
	app.WaitFor("id:panel-locked-overlay", 2*time.Second)
	if app.Exists("text:私密剪贴板记录") {
		t.Fatal("stale clipboard content remained visible after locking")
	}
	app.WaitForGone("id:filter-text", 2*time.Second)
}

func TestPanelBlankListDragDisabledWhileLocked(t *testing.T) {
	lock := &fakePersonalLock{updates: make(chan struct{}, 2)}
	lock.unlocked.Store(false)
	history := &fakeHistory{
		items: []presentation.HistoryItem{{ID: "row-1", Kind: "text", Title: "已解锁记录"}},
	}

	var blankDrag func(x, y float64) bool
	app := nsgotest.Start(t, func(cx *core.Scope) core.Node {
		main, _, blank, _, _ := ClipboardPanelWindows(Model{History: history, PersonalLock: lock})
		blankDrag = blank
		return main(cx)
	}, nsgotest.Environment(panelTestEnv(core.LifecycleActive)), nsgotest.Size(panelCardWidth, panelCardHeight))

	unlockBounds := app.WaitFor("id:panel-unlock-personal", 2*time.Second).Bounds()
	listBounds := app.WaitFor("id:history-list", 2*time.Second).Bounds()
	if blankDrag == nil {
		t.Fatal("ClipboardPanelWindows returned nil blankListDrag")
	}
	unlockX := float64(unlockBounds.Origin.X + unlockBounds.Size.Width/2)
	unlockY := float64(unlockBounds.Origin.Y + unlockBounds.Size.Height/2)
	if blankDrag(unlockX, unlockY) {
		t.Fatalf("blankListDragAt(%v, %v) returned true over unlock button while locked", unlockX, unlockY)
	}
	listX := float64(listBounds.Origin.X + listBounds.Size.Width/2)
	listY := float64(listBounds.Origin.Y + listBounds.Size.Height/2)
	if blankDrag(listX, listY) {
		t.Fatalf("blankListDragAt(%v, %v) returned true over list area while locked", listX, listY)
	}

	// Unlocking restores normal blank-area dragging below the row.
	app.Press("id:panel-unlock-personal")
	rowBounds := app.WaitFor("id:history-row-row-1", 2*time.Second).Bounds()
	belowY := float64(rowBounds.Origin.Y+rowBounds.Size.Height) + 60
	if !blankDrag(listX, belowY) {
		t.Fatalf("blankListDragAt(%v, %v) returned false after unlock", listX, belowY)
	}
}

func TestPanelFetchPhoneImageSelectsNewItemWithAndWithoutPinnedItems(t *testing.T) {
	t.Run("without pinned items selects newly fetched image at index 0", func(t *testing.T) {
		history := &fakeHistory{
			items: []presentation.HistoryItem{
				{ID: "item-1", Kind: "text", Title: "普通文字"},
			},
		}
		transfer := &fakeTransfer{
			result: TransferResult{Message: "已同步到笔记本"},
			onFetch: func() TransferResult {
				history.mu.Lock()
				history.items = append([]presentation.HistoryItem{
					{ID: "img-new-0", Kind: "image", Title: "手机截图零"},
				}, history.items...)
				history.mu.Unlock()
				return TransferResult{Message: "已取得手机最新图片", ItemID: "img-new-0"}
			},
		}
		app := startPanel(t, Model{History: history, Transfer: transfer})
		app.WaitFor("text:普通文字", 2*time.Second)

		app.Press("id:transfer-fetch-phone")
		app.WaitFor("id:history-list >> text:手机截图零", 2*time.Second)
		app.WaitUntil(2*time.Second, func() bool {
			history.mu.Lock()
			defer history.mu.Unlock()
			return history.previewedID == "img-new-0"
		})

		app.Press("id:transfer-send-laptop")
		app.WaitUntil(2*time.Second, func() bool {
			transfer.mu.Lock()
			defer transfer.mu.Unlock()
			return len(transfer.calls) == 2 && transfer.calls[1] == "laptop:img-new-0"
		})
	})

	t.Run("with pinned item at index 0 selects newly fetched image at index 1", func(t *testing.T) {
		history := &fakeHistory{
			items: []presentation.HistoryItem{
				{ID: "pin-1", Kind: "text", Title: "置顶条目", Pinned: true},
				{ID: "item-1", Kind: "text", Title: "普通文字"},
			},
		}
		transfer := &fakeTransfer{
			result: TransferResult{Message: "已同步到笔记本"},
			onFetch: func() TransferResult {
				history.mu.Lock()
				// New unpinned image lands right after pinned item at index 1.
				history.items = []presentation.HistoryItem{
					history.items[0],
					{ID: "img-new-1", Kind: "image", Title: "手机截图一"},
					history.items[1],
				}
				history.mu.Unlock()
				return TransferResult{Message: "已取得手机最新图片", ItemID: "img-new-1"}
			},
		}
		app := startPanel(t, Model{History: history, Transfer: transfer})
		app.WaitFor("text:置顶条目", 2*time.Second)

		app.Press("id:transfer-fetch-phone")
		app.WaitFor("id:history-list >> text:手机截图一", 2*time.Second)
		app.WaitUntil(2*time.Second, func() bool {
			history.mu.Lock()
			defer history.mu.Unlock()
			return history.previewedID == "img-new-1"
		})

		app.Press("id:transfer-send-laptop")
		app.WaitUntil(2*time.Second, func() bool {
			transfer.mu.Lock()
			defer transfer.mu.Unlock()
			return len(transfer.calls) == 2 && transfer.calls[1] == "laptop:img-new-1"
		})
	})
}

func TestPanelFooterTransferButtonsFitAndTriggerActions(t *testing.T) {
	history := &fakeHistory{
		items: []presentation.HistoryItem{
			{ID: "item-1", Kind: "text", Title: "测试中文剪贴板条目"},
		},
	}
	transfer := &fakeTransfer{
		result: TransferResult{Message: "已提交给手机"},
		onFetch: func() TransferResult {
			history.mu.Lock()
			history.items = append([]presentation.HistoryItem{
				{ID: "img-new", Kind: "image", Title: "手机新图"},
			}, history.items...)
			history.mu.Unlock()
			return TransferResult{Message: "已取得手机最新图片", ItemID: "img-new"}
		},
	}
	app := startPanel(t, Model{History: history, Transfer: transfer})
	app.WaitFor("text:测试中文剪贴板条目", 2*time.Second)

	footer := app.WaitFor("id:history-footer", 2*time.Second)
	laptopBtn := app.WaitFor("id:transfer-send-laptop", 2*time.Second)
	phoneBtn := app.WaitFor("id:transfer-send-phone", 2*time.Second)
	fetchBtn := app.WaitFor("id:transfer-fetch-phone", 2*time.Second)
	shortcutsBtn := app.WaitFor("id:history-shortcuts", 2*time.Second)

	// Verify buttons sit side-by-side inside the 420pt footer with zero overlap.
	buttons := []*core.Bounds{
		ptrBounds(laptopBtn.Bounds()),
		ptrBounds(phoneBtn.Bounds()),
		ptrBounds(fetchBtn.Bounds()),
		ptrBounds(shortcutsBtn.Bounds()),
	}
	footerBounds := footer.Bounds()
	for i, b := range buttons {
		if b.Size.Width <= 0 || b.Size.Height <= 0 {
			t.Fatalf("footer button %d has empty bounds: %+v", i, *b)
		}
		if b.Origin.X < footerBounds.Origin.X || b.Origin.X+b.Size.Width > footerBounds.Origin.X+footerBounds.Size.Width+0.5 {
			t.Fatalf("footer button %d overflows footer %+v: %+v", i, footerBounds, *b)
		}
		if i > 0 && b.Origin.X < buttons[i-1].Origin.X+buttons[i-1].Size.Width-0.5 {
			t.Fatalf("footer button %d overlaps previous button: prev=%+v cur=%+v", i, *buttons[i-1], *b)
		}
	}

	// Verify selection accent uses owner #00A650.
	if historyRowSelectionLightHex != 0x00A650 {
		t.Fatalf("selection light hex = %#x, want 0x00A650", historyRowSelectionLightHex)
	}

	// Trigger send to phone and verify toast.
	app.Press("id:transfer-send-phone")
	app.WaitFor("text:已提交给手机", 2*time.Second)

	// Trigger fetch phone image and verify toast + new row appears.
	app.Press("id:transfer-fetch-phone")
	app.WaitFor("text:已取得手机最新图片", 2*time.Second)
	app.WaitFor("id:history-list >> text:手机新图", 2*time.Second)

	// Non-success receipts (e.g. phone disconnected / timeout) show as warning alerts.
	transfer.mu.Lock()
	transfer.result = TransferResult{Message: "手机未连接"}
	transfer.mu.Unlock()
	app.Press("id:transfer-send-phone")
	warnToast := app.WaitFor("text:手机未连接", 2*time.Second)
	if warnToast.Text != "手机未连接" {
		t.Fatalf("warning toast text = %q", warnToast.Text)
	}
	if !isTransferWarningMessage("传输超时，结果未确认") || isTransferWarningMessage("已同步到笔记本通道") {
		t.Fatal("transfer warning classification mismatch")
	}
}

func TestPanelChineseIMECompositionYieldsEscEnterBackspaceAndArrows(t *testing.T) {
	history := &fakeHistory{
		items: []presentation.HistoryItem{
			{ID: "one", Kind: "text", Title: "第一条记录", CanDelete: true, DeleteConfirm: true},
			{ID: "two", Kind: "text", Title: "第二条记录", CanDelete: true, DeleteConfirm: true},
		},
	}
	hidden := 0
	app := startPanel(t, Model{History: history, OnHide: func() { hidden++ }})
	app.WaitFor("text:第一条记录", 2*time.Second)
	waitForSearchFocus(t, app, "panel open")

	// Start Chinese IME composition in an empty search field.
	app.Compose("id:history-search", "nihao")

	// Escape must NOT hide the panel while IME is composing.
	app.Key("escape")
	app.Settle()
	if hidden != 0 {
		t.Fatalf("escape hid panel %d times while IME was composing, want 0", hidden)
	}

	// Backspace and Delete must NOT open the delete confirmation dialog while composing.
	app.Key("backspace")
	app.Key("delete")
	app.Settle()
	if app.Exists("id:delete-confirm") {
		t.Fatal("backspace/delete opened delete confirmation while IME was composing")
	}

	// Down / PageDown must NOT move selection away from the first item while composing.
	app.Key("down")
	app.Key("pagedown")
	app.Settle()
	history.mu.Lock()
	previewed := history.previewedID
	history.mu.Unlock()
	if previewed != "one" {
		t.Fatalf("selection moved to %q while IME was composing, want one", previewed)
	}

	// Enter must NOT paste while IME is composing.
	app.Key("enter")
	app.Settle()
	history.mu.Lock()
	pastedWhileComposing := history.pasteCalls
	history.mu.Unlock()
	if pastedWhileComposing != 0 {
		t.Fatalf("enter pasted %d times while IME was composing, want 0", pastedWhileComposing)
	}

	// End composition: panel shortcuts immediately resume normal behavior.
	app.Compose("id:history-search", "")
	app.Key("down")
	app.WaitUntil(2*time.Second, func() bool {
		history.mu.Lock()
		defer history.mu.Unlock()
		return history.previewedID == "two"
	})
	app.Key("backspace")
	app.WaitFor("id:delete-confirm", 2*time.Second)
	app.Press("id:delete-cancel")
	app.WaitForGone("id:delete-confirm", 2*time.Second)

	app.Key("escape")
	app.WaitUntil(2*time.Second, func() bool { return hidden == 1 })
	if hidden != 1 {
		t.Fatalf("escape after IME composition hid panel %d times, want 1", hidden)
	}
}

func TestPanelGroupPromptIMECloseRestoresMainShortcuts(t *testing.T) {
	history := &fakeHistory{
		items: []presentation.HistoryItem{
			{ID: "one", Kind: "text", Title: "第一条记录", CanDelete: true, DeleteConfirm: true},
			{ID: "two", Kind: "text", Title: "第二条记录", CanDelete: true, DeleteConfirm: true},
		},
	}
	hidden := 0
	app := startPanel(t, Model{History: history, OnHide: func() { hidden++ }})
	app.WaitFor("text:第一条记录", 2*time.Second)

	// Open group prompt and start Chinese IME composition.
	app.Key("mod+n")
	app.WaitFor("id:group-name-input", 2*time.Second)
	app.Compose("id:group-name-input", "gongzuo")

	// Escape while composing in group-prompt must NOT close the prompt or panel.
	app.Key("escape")
	app.Settle()
	if !app.Exists("id:group-name-input") {
		t.Fatal("escape closed group prompt while IME was composing")
	}
	if hidden != 0 {
		t.Fatalf("escape hid panel %d times while group prompt IME was composing", hidden)
	}

	// Clicking a capsule tab dismisses group-prompt while composing without blur/composition-end.
	app.Press("id:capsule-all")
	app.WaitForGone("id:group-name-input", 2*time.Second)

	// Main-panel shortcuts (arrows, backspace, enter, escape) must work immediately.
	app.Key("down")
	app.WaitUntil(2*time.Second, func() bool {
		history.mu.Lock()
		defer history.mu.Unlock()
		return history.previewedID == "two"
	})
	app.Key("backspace")
	app.WaitFor("id:delete-confirm", 2*time.Second)
	app.Press("id:delete-cancel")
	app.WaitForGone("id:delete-confirm", 2*time.Second)
	waitForSearchFocus(t, app, "cancelling delete after group prompt IME close")

	app.Key("enter")
	waitForPaste(t, app, history, "two")

	app.Key("escape")
	app.WaitUntil(2*time.Second, func() bool { return hidden == 1 })
	if hidden != 1 {
		t.Fatalf("escape after dismissing group prompt hid panel %d times, want 1", hidden)
	}
}

func TestPanelNoteEditorIMEEscapeAndCloseRestoreMainShortcuts(t *testing.T) {
	history := &fakeHistory{
		items: []presentation.HistoryItem{
			{ID: "one", Kind: "text", Title: "第一条记录", CanDelete: true, DeleteConfirm: true},
			{ID: "two", Kind: "text", Title: "第二条记录", CanDelete: true, DeleteConfirm: true},
		},
	}
	hidden := 0
	app := startPanel(t, Model{History: history, OnHide: func() { hidden++ }})
	app.WaitFor("text:第一条记录", 2*time.Second)

	// 1. Escape inside note-editor while composing must NOT close the dialog;
	//    Escape after composition ends DOES close it cleanly.
	app.Key("mod+m")
	app.WaitFor("id:note-editor-input", 2*time.Second)
	app.Compose("id:note-editor-input", "beizhu")
	app.Key("escape")
	app.Settle()
	if !app.Exists("id:note-editor-input") {
		t.Fatal("escape closed note editor while IME was composing")
	}
	if hidden != 0 {
		t.Fatalf("escape hid panel %d times while note editor IME was composing", hidden)
	}

	app.Compose("id:note-editor-input", "")
	app.Key("escape")
	app.WaitForGone("id:note-editor-input", 2*time.Second)
	waitForSearchFocus(t, app, "closing note editor with escape after composition")
	if hidden != 0 {
		t.Fatalf("escape hid panel %d times instead of only closing note editor", hidden)
	}

	// 2. Closing note-editor via Cancel while composing must reset imeComposing
	//    and immediately restore main-panel shortcuts.
	app.Key("mod+m")
	app.WaitFor("id:note-editor-input", 2*time.Second)
	app.Compose("id:note-editor-input", "quxiao")
	app.Press("id:note-cancel")
	app.WaitForGone("id:note-editor-input", 2*time.Second)
	waitForSearchFocus(t, app, "cancelling note editor while composing")

	app.Key("down")
	app.WaitUntil(2*time.Second, func() bool {
		history.mu.Lock()
		defer history.mu.Unlock()
		return history.previewedID == "two"
	})

	// 3. Closing note-editor via Save while composing must also reset imeComposing
	//    and immediately restore main-panel shortcuts.
	app.Key("mod+m")
	app.WaitFor("id:note-editor-input", 2*time.Second)
	app.Compose("id:note-editor-input", "baocun")
	app.Press("id:note-save")
	app.WaitForGone("id:note-editor-input", 2*time.Second)
	waitForSearchFocus(t, app, "saving note editor while composing")

	app.Key("backspace")
	app.WaitFor("id:delete-confirm", 2*time.Second)
	app.Press("id:delete-cancel")
	app.WaitForGone("id:delete-confirm", 2*time.Second)

	app.Key("escape")
	app.WaitUntil(2*time.Second, func() bool { return hidden == 1 })
	if hidden != 1 {
		t.Fatalf("escape after closing note editor hid panel %d times, want 1", hidden)
	}
}

func ptrBounds(b core.Bounds) *core.Bounds { return &b }
