//go:build windows

package desktopapp

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"strings"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/ayangweb/EcoPaste/internal/clipboard"
	"github.com/ayangweb/EcoPaste/internal/database"
	"github.com/ayangweb/EcoPaste/internal/desktopui"
	nativewindows "github.com/ayangweb/EcoPaste/internal/native/windows"
	"github.com/ayangweb/EcoPaste/internal/storage"
)

const (
	defaultTransferPython  = `E:\Projects\Tools\TimeAudit\.venv\Scripts\python.exe`
	defaultTransferCWD     = `E:\Projects\Tools\TimeAudit`
	defaultTransferTimeout = 120 * time.Second
	transferCreateNoWindow = 0x08000000
)

type transferRequest struct {
	Target     string  `json:"target"`
	Generation int64   `json:"generation"`
	Until      int64   `json:"until"`
	EventID    *string `json:"event_id"`
	Text       *string `json:"text"`
	PNG        *string `json:"png"`
}

type transferResponse struct {
	Message string `json:"message"`
	PNG     string `json:"png"`
}

type windowsTransfer struct {
	db         *database.DB
	images     *storage.ImageStore
	runtime    *windowsClipboardRuntime
	readLease  func() *nativewindows.PersonalLease
	pythonPath string
	workDir    string
	timeout    time.Duration
	inFlight   atomic.Bool
}

func newWindowsTransfer(
	db *database.DB,
	images *storage.ImageStore,
	runtime *windowsClipboardRuntime,
	readLease func() *nativewindows.PersonalLease,
) *windowsTransfer {
	if readLease == nil {
		readLease = nativewindows.ReadPersonalLease
	}
	return &windowsTransfer{
		db:        db,
		images:    images,
		runtime:   runtime,
		readLease: readLease,
		timeout:   defaultTransferTimeout,
	}
}

func (t *windowsTransfer) SendToLaptop(ctx context.Context, itemID string) (desktopui.TransferResult, error) {
	return t.sendItem(ctx, "laptop", itemID)
}

func (t *windowsTransfer) SendToPhone(ctx context.Context, itemID string) (desktopui.TransferResult, error) {
	return t.sendItem(ctx, "phone", itemID)
}

func (t *windowsTransfer) FetchPhoneImage(ctx context.Context) (desktopui.TransferResult, error) {
	return t.execute(ctx, "fetch", "")
}

func (t *windowsTransfer) sendItem(ctx context.Context, target, itemID string) (desktopui.TransferResult, error) {
	if strings.TrimSpace(itemID) == "" {
		return desktopui.TransferResult{}, errors.New("请先选中一条记录")
	}
	return t.execute(ctx, target, itemID)
}

func (t *windowsTransfer) execute(ctx context.Context, target, itemID string) (desktopui.TransferResult, error) {
	if t == nil {
		return desktopui.TransferResult{}, errors.New("跨端传输服务不可用")
	}
	if !t.inFlight.CompareAndSwap(false, true) {
		return desktopui.TransferResult{}, errors.New("正在传输中，请稍候")
	}
	defer t.inFlight.Store(false)

	lease := t.readLease()
	if lease == nil {
		return desktopui.TransferResult{}, nativewindows.ErrPersonalDataLocked
	}

	req := transferRequest{
		Target:     target,
		Generation: lease.Generation,
		Until:      lease.Until,
	}
	if target != "fetch" {
		if t.db == nil {
			return desktopui.TransferResult{}, errors.New("剪贴板数据库不可用")
		}
		entry, err := t.db.FindByID(ctx, itemID)
		if err != nil {
			return desktopui.TransferResult{}, err
		}
		if entry == nil {
			return desktopui.TransferResult{}, errors.New("所选记录不存在")
		}
		eventID := entry.ID
		if !strings.HasPrefix(eventID, "evt_") {
			eventID = "evt_" + eventID
		}
		req.EventID = &eventID
		switch entry.Kind {
		case database.KindImage:
			if t.images == nil {
				return desktopui.TransferResult{}, errors.New("图片存储不可用")
			}
			pngBytes, err := t.images.Read(entry.Content)
			if err != nil {
				return desktopui.TransferResult{}, fmt.Errorf("读取图片失败：%w", err)
			}
			encoded := base64.StdEncoding.EncodeToString(pngBytes)
			req.PNG = &encoded
		case database.KindFiles:
			text := strings.Join(clipboard.DecodeFiles(entry.Content), "\n")
			req.Text = &text
		default:
			text := entry.Content
			if entry.SearchText != nil && *entry.SearchText != "" {
				text = *entry.SearchText
			}
			req.Text = &text
		}
	}

	payload, err := json.Marshal(req)
	if err != nil {
		return desktopui.TransferResult{}, err
	}

	// Re-check lease right before launching the child process.
	if after := t.readLease(); !lease.Same(after) {
		return desktopui.TransferResult{}, nativewindows.ErrPersonalDataLocked
	}

	timeout := t.timeout
	if timeout <= 0 {
		timeout = defaultTransferTimeout
	}
	runCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	pythonExe := t.resolvePython()
	workDir := t.resolveWorkDir()
	// Payloads travel ONLY on stdin/stdout, never on process argv.
	cmd := exec.CommandContext(runCtx, pythonExe, "-B", "-m", "clipboard_history.quick_transfer")
	cmd.Dir = workDir
	cmd.Stdin = bytes.NewReader(payload)
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	cmd.SysProcAttr = &syscall.SysProcAttr{
		HideWindow:    true,
		CreationFlags: transferCreateNoWindow,
	}

	runErr := cmd.Run()
	if errors.Is(runCtx.Err(), context.DeadlineExceeded) {
		return desktopui.TransferResult{Message: "传输超时，结果未确认"}, nil
	}
	if ctx.Err() != nil {
		return desktopui.TransferResult{}, ctx.Err()
	}
	if after := t.readLease(); !lease.Same(after) {
		return desktopui.TransferResult{}, nativewindows.ErrPersonalDataLocked
	}
	if runErr != nil {
		return desktopui.TransferResult{}, errors.New("跨端传输失败，请检查设备连接后重试")
	}

	var resp transferResponse
	if err := json.Unmarshal(bytes.TrimSpace(stdout.Bytes()), &resp); err != nil {
		return desktopui.TransferResult{}, errors.New("跨端传输返回格式异常")
	}

	if resp.PNG != "" {
		pngBytes, err := base64.StdEncoding.DecodeString(resp.PNG)
		if err != nil || len(pngBytes) == 0 {
			return desktopui.TransferResult{}, errors.New("解码手机图片失败")
		}
		itemID, err := t.ingestFetchedPNG(ctx, pngBytes)
		if err != nil {
			return desktopui.TransferResult{}, err
		}
		return desktopui.TransferResult{
			Message: "已取得手机最新图片",
			ItemID:  itemID,
		}, nil
	}

	msg := strings.TrimSpace(resp.Message)
	if msg == "" {
		msg = "操作已完成"
	}
	return desktopui.TransferResult{Message: msg}, nil
}

func (t *windowsTransfer) ingestFetchedPNG(ctx context.Context, pngBytes []byte) (string, error) {
	if t.db == nil || t.images == nil {
		return "", errors.New("剪贴板存储不可用")
	}
	stored, err := t.images.StorePNG(pngBytes)
	if err != nil {
		return "", fmt.Errorf("保存手机图片失败：%w", err)
	}
	now := time.Now().UTC()
	item := &database.Item{
		Kind:        database.KindImage,
		Content:     stored.FileName,
		ContentHash: database.Hash(database.KindImage, stored.FileName),
		Size:        &stored.Size,
		Width:       &stored.Width,
		Height:      &stored.Height,
		CreatedAt:   now,
		UpdatedAt:   now,
	}
	var itemID string
	if t.runtime != nil {
		t.runtime.dataMu.Lock()
		itemID, _, err = t.db.Upsert(ctx, item)
		t.runtime.dataMu.Unlock()
	} else {
		itemID, _, err = t.db.Upsert(ctx, item)
	}
	if err != nil {
		return "", fmt.Errorf("记录手机图片失败：%w", err)
	}
	// Place on clipboard via the guarded writer so the watcher does not create
	// a duplicate observation and the user can paste immediately.
	if t.runtime != nil && t.runtime.service != nil && t.runtime.service.Writer != nil {
		entry := *item
		entry.ID = itemID
		_, _ = t.runtime.service.WriteItem(ctx, &entry, false)
	}
	if t.runtime != nil {
		t.runtime.signal()
	}
	return itemID, nil
}

func (t *windowsTransfer) resolvePython() string {
	if t.pythonPath != "" {
		return t.pythonPath
	}
	if env := strings.TrimSpace(os.Getenv("ECOPASTE_TRANSFER_PYTHON")); env != "" {
		return env
	}
	return defaultTransferPython
}

func (t *windowsTransfer) resolveWorkDir() string {
	if t.workDir != "" {
		return t.workDir
	}
	if env := strings.TrimSpace(os.Getenv("ECOPASTE_TRANSFER_CWD")); env != "" {
		return env
	}
	return defaultTransferCWD
}
