//go:build windows

package desktopapp

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"image"
	"image/color"
	"image/png"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/ayangweb/EcoPaste/internal/database"
	nativewindows "github.com/ayangweb/EcoPaste/internal/native/windows"
	"github.com/ayangweb/EcoPaste/internal/storage"
)

func testPythonExecutable(t *testing.T) string {
	t.Helper()
	if _, err := os.Stat(defaultTransferPython); err == nil {
		return defaultTransferPython
	}
	if path, err := exec.LookPath("python"); err == nil {
		return path
	}
	t.Skip("python interpreter unavailable for mock quick_transfer contract test")
	return ""
}

func writeMockQuickTransferModule(t *testing.T, workDir, scriptBody string) {
	t.Helper()
	pkgDir := filepath.Join(workDir, "clipboard_history")
	if err := os.MkdirAll(pkgDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(pkgDir, "__init__.py"), nil, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(pkgDir, "quick_transfer.py"), []byte(scriptBody), 0o644); err != nil {
		t.Fatal(err)
	}
}

func makeSmallPNG(t *testing.T) []byte {
	t.Helper()
	var buf bytes.Buffer
	img := image.NewNRGBA(image.Rect(0, 0, 4, 4))
	img.SetNRGBA(1, 1, color.NRGBA{R: 0x00, G: 0xA6, B: 0x50, A: 0xFF})
	if err := png.Encode(&buf, img); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

func TestWindowsTransferStdinStdoutContract(t *testing.T) {
	pythonExe := testPythonExecutable(t)
	dir := t.TempDir()
	db, err := database.Open(filepath.Join(dir, "clipboard.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	images := storage.NewImageStore(filepath.Join(dir, "resources"))

	ctx := context.Background()
	secretPayload := "私密跨端正文-不应出现在命令行"
	item := &database.Item{
		Kind:    database.KindText,
		Content: secretPayload,
	}
	itemID, _, err := db.Upsert(ctx, item)
	if err != nil {
		t.Fatal(err)
	}

	samplePNG := makeSmallPNG(t)
	samplePNGB64 := base64.StdEncoding.EncodeToString(samplePNG)

	workDir := filepath.Join(dir, "mockwork")
	recordFile := filepath.Join(dir, "recorded.json")
	writeMockQuickTransferModule(t, workDir, `
import json, os, sys, time
req = json.load(sys.stdin)
mode = os.environ.get("MOCK_TRANSFER_MODE", "")
if mode == "sleep":
    time.sleep(2.0)
    json.dump({"message": "late"}, sys.stdout)
    raise SystemExit(0)
with open(os.environ["MOCK_RECORD_PATH"], "w", encoding="utf-8") as fh:
    json.dump({"argv": sys.argv, "req": req}, fh, ensure_ascii=False)
if req["target"] == "fetch":
    json.dump({"png": os.environ["MOCK_FETCH_PNG"]}, sys.stdout)
else:
    json.dump({"message": "已提交给" + req["target"]}, sys.stdout)
`)

	t.Setenv("MOCK_RECORD_PATH", recordFile)
	t.Setenv("MOCK_FETCH_PNG", samplePNGB64)

	activeLease := &nativewindows.PersonalLease{Generation: 9, Until: 1_900_000_000}
	tr := newWindowsTransfer(db, images, nil, func() *nativewindows.PersonalLease { return activeLease })
	tr.pythonPath = pythonExe
	tr.workDir = workDir
	tr.timeout = 10 * time.Second

	// 1. Send text to phone: verify stdin JSON contract and zero leakage in argv.
	res, err := tr.SendToPhone(ctx, itemID)
	if err != nil {
		t.Fatalf("SendToPhone: %v", err)
	}
	if res.Message != "已提交给phone" {
		t.Fatalf("message = %q, want 已提交给phone", res.Message)
	}
	rawRec, err := os.ReadFile(recordFile)
	if err != nil {
		t.Fatal(err)
	}
	var recorded struct {
		Argv []string       `json:"argv"`
		Req  map[string]any `json:"req"`
	}
	if err := json.Unmarshal(rawRec, &recorded); err != nil {
		t.Fatal(err)
	}
	for _, arg := range recorded.Argv {
		if strings.Contains(arg, secretPayload) {
			t.Fatalf("clipboard text leaked into argv: %v", recorded.Argv)
		}
	}
	if recorded.Req["target"] != "phone" || recorded.Req["text"] != secretPayload {
		t.Fatalf("unexpected stdin payload: %+v", recorded.Req)
	}
	if gotGen := int64(recorded.Req["generation"].(float64)); gotGen != 9 {
		t.Fatalf("generation = %d, want 9", gotGen)
	}

	// 2. Fetch phone image: stores PNG and inserts into EcoPaste DB.
	fetchRes, err := tr.FetchPhoneImage(ctx)
	if err != nil {
		t.Fatalf("FetchPhoneImage: %v", err)
	}
	if fetchRes.Message != "已取得手机最新图片" || fetchRes.ItemID == "" {
		t.Fatalf("fetch result = %+v", fetchRes)
	}
	fetchedEntry, err := db.FindByID(ctx, fetchRes.ItemID)
	if err != nil || fetchedEntry == nil {
		t.Fatalf("FindByID(%s): %v", fetchRes.ItemID, err)
	}
	if fetchedEntry.Kind != database.KindImage {
		t.Fatalf("fetched kind = %q, want image", fetchedEntry.Kind)
	}
	storedPNG, err := images.Read(fetchedEntry.Content)
	if err != nil || !bytes.Equal(storedPNG, samplePNG) {
		t.Fatalf("stored PNG mismatch: err=%v len=%d", err, len(storedPNG))
	}

	// 3. Timeout returns friendly Chinese receipt without hanging.
	t.Setenv("MOCK_TRANSFER_MODE", "sleep")
	tr.timeout = 250 * time.Millisecond
	timeoutRes, err := tr.SendToLaptop(ctx, itemID)
	if err != nil {
		t.Fatalf("timeout returned error %v, want receipt message", err)
	}
	if timeoutRes.Message != "传输超时，结果未确认" {
		t.Fatalf("timeout message = %q", timeoutRes.Message)
	}

	// 4. Locked lease rejects transfer immediately.
	t.Setenv("MOCK_TRANSFER_MODE", "")
	activeLease = nil
	if _, err := tr.SendToPhone(ctx, itemID); !errors.Is(err, nativewindows.ErrPersonalDataLocked) {
		t.Fatalf("locked SendToPhone err = %v, want ErrPersonalDataLocked", err)
	}
}
