//go:build windows

package storage

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/nsgo-dev/nsgo/core"
)

func TestDefaultBaseResolutionOrderOnWindows(t *testing.T) {
	origRegistry := machineRegistryPath
	t.Cleanup(func() { machineRegistryPath = origRegistry })

	t.Run("ECOPASTE_HOME overrides everything", func(t *testing.T) {
		home := t.TempDir()
		t.Setenv("ECOPASTE_HOME", home)
		t.Setenv("PERSONALOS_CLIPBOARD_DATA_ROOT", `E:\CustomRoot`)
		t.Setenv("LOCALAPPDATA", `C:\Users\tester\AppData\Local`)

		base, err := DefaultBase()
		if err != nil {
			t.Fatal(err)
		}
		want, err := filepath.Abs(home)
		if err != nil {
			t.Fatal(err)
		}
		if base != want {
			t.Fatalf("DefaultBase() = %q, want %q", base, want)
		}
	})

	t.Run("PERSONALOS_CLIPBOARD_DATA_ROOT takes priority over registry and LocalAppData", func(t *testing.T) {
		root := t.TempDir()
		t.Setenv("ECOPASTE_HOME", "")
		t.Setenv("PERSONALOS_CLIPBOARD_DATA_ROOT", root)
		t.Setenv("LOCALAPPDATA", `C:\Users\tester\AppData\Local`)
		machineRegistryPath = filepath.Join(t.TempDir(), "missing.json")

		base, err := DefaultBase()
		if err != nil {
			t.Fatal(err)
		}
		want := filepath.Join(root, "ecopaste")
		if base != want {
			t.Fatalf("DefaultBase() = %q, want %q", base, want)
		}
	})

	t.Run("machine registry clipboard_history_data_root resolves before LocalAppData", func(t *testing.T) {
		regDir := t.TempDir()
		dataRoot := filepath.Join(regDir, "ClipboardHistory")
		regFile := filepath.Join(regDir, "password_center_machine.json")
		body := `{"broker":{"runtime":{"clipboard_history_data_root":` + `"` + filepath.ToSlash(dataRoot) + `"` + `}}}`
		if err := os.WriteFile(regFile, []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
		t.Setenv("ECOPASTE_HOME", "")
		t.Setenv("PERSONALOS_CLIPBOARD_DATA_ROOT", "")
		t.Setenv("LOCALAPPDATA", `C:\Users\tester\AppData\Local`)
		machineRegistryPath = regFile

		base, err := DefaultBase()
		if err != nil {
			t.Fatal(err)
		}
		want := filepath.Join(dataRoot, "ecopaste")
		if base != want {
			t.Fatalf("DefaultBase() = %q, want %q", base, want)
		}
	})

	t.Run("falls back to LocalAppData PersonalOS ClipboardHistory ecopaste", func(t *testing.T) {
		local := `C:\Users\tester\AppData\Local`
		t.Setenv("ECOPASTE_HOME", "")
		t.Setenv("PERSONALOS_CLIPBOARD_DATA_ROOT", "")
		t.Setenv("LOCALAPPDATA", local)
		machineRegistryPath = filepath.Join(t.TempDir(), "missing.json")

		base, err := DefaultBase()
		if err != nil {
			t.Fatal(err)
		}
		want := filepath.Join(local, "PersonalOS", "ClipboardHistory", "ecopaste")
		if base != want {
			t.Fatalf("DefaultBase() = %q, want %q", base, want)
		}
	})
}

func TestTimeAuditReleaseIdentityResolvesProdMode(t *testing.T) {
	const appID = "com.timeaudit.quick-clipboard"
	if got := resolveMode(appID, false, "", true); got != Prod {
		t.Fatalf("resolveMode(%q, false, '', true) = %q, want %q", appID, got, Prod)
	}
	if err := ValidateDevelopmentIdentity(core.AppInfo{ID: appID, Development: false}); err != nil {
		t.Fatalf("ValidateDevelopmentIdentity(release) = %v, want nil", err)
	}
}
