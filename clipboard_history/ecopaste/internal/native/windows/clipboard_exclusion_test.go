//go:build windows

package windows

import (
	"encoding/binary"
	"testing"
)

func TestIsClipboardExcluded(t *testing.T) {
	const (
		fmtExclude      uintptr = 0xC001
		fmtViewerIgnore uintptr = 0xC002
		fmtCanInclude   uintptr = 0xC003
		fmtCanUpload    uintptr = 0xC004
	)

	dword := func(v uint32) []byte {
		buf := make([]byte, 4)
		binary.LittleEndian.PutUint32(buf, v)
		return buf
	}

	cases := []struct {
		name    string
		formats map[uintptr][]byte
		want    bool
	}{
		{
			name:    "normal text without privacy formats is allowed",
			formats: map[uintptr][]byte{cfUnicodeText: encodeUTF16Z("hello world")},
			want:    false,
		},
		{
			name: "ExcludeClipboardContentFromMonitorProcessing skips immediately",
			formats: map[uintptr][]byte{
				cfUnicodeText: encodeUTF16Z("secret"),
				fmtExclude:    dword(1),
			},
			want: true,
		},
		{
			name: "Clipboard Viewer Ignore skips immediately",
			formats: map[uintptr][]byte{
				cfUnicodeText:   encodeUTF16Z("secret"),
				fmtViewerIgnore: nil,
			},
			want: true,
		},
		{
			name: "CanIncludeInClipboardHistory == 0 skips immediately (PasswordCenter)",
			formats: map[uintptr][]byte{
				cfUnicodeText: encodeUTF16Z("secret"),
				fmtCanInclude: dword(0),
			},
			want: true,
		},
		{
			name: "CanIncludeInClipboardHistory == 1 is allowed",
			formats: map[uintptr][]byte{
				cfUnicodeText: encodeUTF16Z("normal"),
				fmtCanInclude: dword(1),
			},
			want: false,
		},
		{
			name: "CanUploadToCloudClipboard == 0 alone is allowed",
			formats: map[uintptr][]byte{
				cfUnicodeText: encodeUTF16Z("local only"),
				fmtCanUpload:  dword(0),
			},
			want: false,
		},
		{
			name: "CanUploadToCloudClipboard == 0 with CanIncludeInClipboardHistory == 1 is allowed",
			formats: map[uintptr][]byte{
				cfUnicodeText: encodeUTF16Z("local only"),
				fmtCanUpload:  dword(0),
				fmtCanInclude: dword(1),
			},
			want: false,
		},
		{
			name: "truncated CanIncludeInClipboardHistory payload does not panic",
			formats: map[uintptr][]byte{
				fmtCanInclude: []byte{0x00, 0x00},
			},
			want: false,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			hasFormat := func(fmt uintptr) bool {
				_, ok := tc.formats[fmt]
				return ok
			}
			readFormat := func(fmt uintptr) ([]byte, bool) {
				raw, ok := tc.formats[fmt]
				return raw, ok && len(raw) > 0
			}
			if got := isClipboardExcluded(hasFormat, readFormat, fmtExclude, fmtViewerIgnore, fmtCanInclude); got != tc.want {
				t.Fatalf("isClipboardExcluded() = %v, want %v", got, tc.want)
			}
		})
	}
}
