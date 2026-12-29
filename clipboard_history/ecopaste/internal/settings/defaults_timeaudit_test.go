package settings

import "testing"

func TestTimeAuditOwnerDefaults(t *testing.T) {
	got := Default()
	if !got.Shortcuts.OpenClipboard.Enabled || got.Shortcuts.OpenClipboard.Keys != "Control+Alt+V" {
		t.Fatalf("OpenClipboard = %+v, want enabled Control+Alt+V", got.Shortcuts.OpenClipboard)
	}
	if got.Shortcuts.WinV {
		t.Fatal("WinV default must be false so native Win+V remains untouched")
	}
	if got.Clipboard.Content.AutoPaste != AutoPasteSingleClickPaste {
		t.Fatalf("AutoPaste = %q, want %q", got.Clipboard.Content.AutoPaste, AutoPasteSingleClickPaste)
	}
	if got.Clipboard.Sensitive.Handling != SecretHandlingSkip {
		t.Fatalf("Sensitive.Handling = %q, want %q", got.Clipboard.Sensitive.Handling, SecretHandlingSkip)
	}
	if got.General.AutoCheckUpdate {
		t.Fatal("AutoCheckUpdate default must be false")
	}
	if got.General.AutoStart {
		t.Fatal("AutoStart default must be false")
	}
	if got.Appearance.Language != LanguageZhCN {
		t.Fatalf("Language = %q, want %q", got.Appearance.Language, LanguageZhCN)
	}
	if got.Appearance.Theme != ThemeLight {
		t.Fatalf("Theme = %q, want %q", got.Appearance.Theme, ThemeLight)
	}
}
