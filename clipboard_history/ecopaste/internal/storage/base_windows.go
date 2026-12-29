//go:build windows

package storage

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

const defaultMachineRegistryPath = `E:\PCConfig\registries\password_center_machine.json`

// machineRegistryPath can be overridden in unit tests.
var machineRegistryPath = defaultMachineRegistryPath

type passwordCenterMachineRegistry struct {
	Broker struct {
		Runtime struct {
			ClipboardHistoryDataRoot string `json:"clipboard_history_data_root"`
		} `json:"runtime"`
	} `json:"broker"`
}

// platformBaseDir resolves the Windows EcoPaste storage base directory in
// order:
//  1. ECOPASTE_HOME (handled earlier in DefaultBase)
//  2. PERSONALOS_CLIPBOARD_DATA_ROOT\ecopaste
//  3. clipboard_history_data_root from password_center_machine.json + \ecopaste
//  4. %LOCALAPPDATA%\PersonalOS\ClipboardHistory\ecopaste
func platformBaseDir() (string, error) {
	if root := strings.TrimSpace(os.Getenv("PERSONALOS_CLIPBOARD_DATA_ROOT")); root != "" {
		abs, err := filepath.Abs(root)
		if err != nil {
			return "", fmt.Errorf("resolve PERSONALOS_CLIPBOARD_DATA_ROOT: %w", err)
		}
		return filepath.Join(abs, "ecopaste"), nil
	}
	if root := registryClipboardDataRoot(machineRegistryPath); root != "" {
		abs, err := filepath.Abs(root)
		if err == nil {
			return filepath.Join(abs, "ecopaste"), nil
		}
	}
	if dir := strings.TrimSpace(os.Getenv("LOCALAPPDATA")); dir != "" {
		return filepath.Join(dir, "PersonalOS", "ClipboardHistory", "ecopaste"), nil
	}
	dir, err := os.UserCacheDir()
	if err != nil {
		return "", fmt.Errorf("resolve local application data: %w", err)
	}
	return filepath.Join(dir, "PersonalOS", "ClipboardHistory", "ecopaste"), nil
}

func registryClipboardDataRoot(path string) string {
	if strings.TrimSpace(path) == "" {
		return ""
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return ""
	}
	var reg passwordCenterMachineRegistry
	if err := json.Unmarshal(data, &reg); err != nil {
		return ""
	}
	return strings.TrimSpace(reg.Broker.Runtime.ClipboardHistoryDataRoot)
}
