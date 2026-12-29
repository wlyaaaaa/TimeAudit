package clipboard

import (
	"encoding/base64"
	"encoding/json"
	"math"
	"regexp"
	"strings"
)

// TimeAudit secret detection rules ported from clipboard_history/model.py to
// keep EcoPaste aligned with TimeAudit's local credential protection policy.
var (
	bitlockerRecoveryPattern = regexp.MustCompile(`^(?:[0-9]{6}-){7}[0-9]{6}$`)
	bitlockerInlinePattern   = regexp.MustCompile(`(?:^|[^0-9-])((?:[0-9]{6}-){7}[0-9]{6})(?:$|[^0-9-])`)

	timeAuditKnownPrefixPattern = regexp.MustCompile(
		`(?:sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{24,}|github_pat_[A-Za-z0-9_]{30,}|` +
			`xox[baprs]-[A-Za-z0-9-]{24,}|AIza[A-Za-z0-9_-]{30,}|AKIA[A-Z0-9]{16})`,
	)

	timeAuditSecretAssignmentPattern = regexp.MustCompile(
		`(?im)(?:^|[^a-z0-9_])(?:api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|` +
			`secret(?:[_-]?key)?|password|passwd|client[_-]?secret|token)\b['"]?\s*[:=]\s*['"]?([^\s'";,}]{8,256})`,
	)

	timeAuditBearerPattern = regexp.MustCompile(`(?i)\bBearer\s+([A-Za-z0-9._-]{16,256})\b`)

	dottedCallPattern  = regexp.MustCompile(`^(?:[A-Za-z_]\w*\.)+[A-Za-z_]\w*\(`)
	uuidPattern        = regexp.MustCompile(`^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$`)
	hexPattern         = regexp.MustCompile(`^[0-9a-fA-F]{32,128}$`)
	uriPattern         = regexp.MustCompile(`^[a-zA-Z][a-zA-Z0-9+.-]*://\S+$`)
	tokenEmailPattern  = regexp.MustCompile(`^[^@\s]+@[^@\s]+\.[^@\s]+$`)
	placeholderPattern = regexp.MustCompile(`(?i)(?:example|sample|placeholder|changeme|replace[_-]?me|your[_-]?|dummy|not[_-]?a[_-]?real|<[^>]+>|\$\{[^}]+\})`)
	filenamePattern    = regexp.MustCompile(
		`(?i)^[A-Za-z0-9][A-Za-z0-9._-]*\.` +
			`(?:txt|md|pdf|docx?|xlsx?|pptx?|csv|tsv|json|ya?ml|xml|html?|` +
			`png|jpe?g|gif|webp|svg|mp[34]|wav|zip|7z|rar|tar|gz|exe|msi|` +
			`py|pyw|ps1|psm1|psd1|bat|cmd|vbs|ahk|sh|[cm]?js|jsx|ts|tsx|` +
			`css|scss|cs|c|cpp|h|hpp|java|go|rs|sql|toml|ini|cfg|conf|log|` +
			`dll|sys|reg|inf|cab|msix|appx|iso|img|vhdx?|vmdk|wim|bak|vbk|vib|` +
			`gguf|ggml|safetensors|onnx|ckpt|pt|pth|tflite)$`,
	)
	versionIDPattern = regexp.MustCompile(
		`^(?:[A-Za-z]+[-_])*[vV]?[0-9]+(?:\.[0-9]+){1,3}` +
			`(?:[-_][A-Za-z]+(?:[.-]?[0-9]+)?)?(?:\+[A-Za-z0-9]+(?:[.-][A-Za-z0-9]+)*)?$`,
	)
	modelIDPattern = regexp.MustCompile(
		`^(?:[A-Za-z]+[0-9]+(?:\.[0-9]+)*-[0-9]+(?:\.[0-9]+)?[Bb]` +
			`(?:-[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)*)*(?::[0-9]+[kKmM]?)?|` +
			`[a-z]+(?:-[a-z0-9]+)*-[0-9]{4}-[0-9]{2}-[0-9]{2})$`,
	)
	ordinaryTokenPattern = regexp.MustCompile(
		`^(?:(?i:(?:build|issue|order|ticket)#[0-9]+|windows:[0-9]{2}h[12])|` +
			`[A-Za-z0-9.-]+:[0-9]{2,5}|` +
			`[A-Z][A-Z0-9]*_[A-Z0-9_]+=[A-Za-z_][A-Za-z0-9_.-]*|` +
			`(?i:(?:[a-z_]\w*=)?(?:\$(?:env:)?[a-z_]\w*|%[a-z_]\w*%|process\.env\.[a-z_]\w*))|` +
			`(?:[A-Za-z_]\w*\s*=\s*)?(?:[A-Za-z_]\w*\.)+[A-Za-z_]\w*\([A-Za-z0-9_,'". ]*\);?)$`,
	)
)

func containsTimeAuditSecret(value string) bool {
	if len(value) >= 55 && strings.Contains(value, "-") && bitlockerInlinePattern.MatchString(value) {
		return true
	}
	if len(value) <= 256 && isTokenish(value) {
		return true
	}
	if hasTimeAuditKnownPrefix(value) && matchesTimeAuditKnownPrefix(value) {
		return true
	}
	if strings.ContainsAny(value, ":=") {
		for _, match := range timeAuditSecretAssignmentPattern.FindAllStringSubmatch(value, -1) {
			candidate := match[1]
			if dottedCallPattern.MatchString(candidate) {
				continue
			}
			if isJWTLike(candidate) || bitlockerRecoveryPattern.MatchString(candidate) || isTokenish(candidate) {
				return true
			}
		}
	}
	if hasBearerKeyword(value) {
		for _, match := range timeAuditBearerPattern.FindAllStringSubmatch(value, -1) {
			candidate := match[1]
			if isJWTLike(candidate) || isTokenish(candidate) {
				return true
			}
		}
	}
	return false
}

func hasTimeAuditKnownPrefix(value string) bool {
	return strings.Contains(value, "sk-") ||
		strings.Contains(value, "ghp_") ||
		strings.Contains(value, "github_pat_") ||
		strings.Contains(value, "AIza") ||
		strings.Contains(value, "AKIA") ||
		strings.Contains(value, "xox")
}

func isPrefixBoundaryChar(b byte) bool {
	return (b >= 'A' && b <= 'Z') || (b >= 'a' && b <= 'z') || (b >= '0' && b <= '9') ||
		b == '_' || b == '.' || b == '/' || b == '-'
}

func matchesTimeAuditKnownPrefix(value string) bool {
	for _, loc := range timeAuditKnownPrefixPattern.FindAllStringIndex(value, -1) {
		start, end := loc[0], loc[1]
		if start > 0 && isPrefixBoundaryChar(value[start-1]) {
			continue
		}
		if end < len(value) && isPrefixBoundaryChar(value[end]) {
			continue
		}
		if !placeholderPattern.MatchString(value[start:end]) {
			return true
		}
	}
	return false
}

func hasBearerKeyword(value string) bool {
	for i := 0; i+6 < len(value); i++ {
		if (value[i] == 'B' || value[i] == 'b') && strings.EqualFold(value[i:i+6], "bearer") {
			c := value[i+6]
			if c == ' ' || c == '\t' {
				return true
			}
		}
	}
	return false
}

func shannonEntropy(value string) float64 {
	var counts [128]int
	for i := 0; i < len(value); i++ {
		counts[value[i]]++
	}
	size := float64(len(value))
	entropy := 0.0
	for _, n := range counts {
		if n == 0 {
			continue
		}
		p := float64(n) / size
		entropy -= p * math.Log2(p)
	}
	return entropy
}

func isJWTLike(value string) bool {
	parts := strings.Split(value, ".")
	if len(parts) != 3 || len(parts[0]) < 12 || len(parts[1]) < 12 || len(parts[2]) < 12 {
		return false
	}
	decoded, err := base64.RawURLEncoding.DecodeString(strings.TrimRight(parts[0], "="))
	if err != nil {
		return false
	}
	var header map[string]any
	if err := json.Unmarshal(decoded, &header); err != nil {
		return false
	}
	alg, ok := header["alg"].(string)
	return ok && alg != ""
}

func isTokenish(value string) bool {
	if len(value) < 8 || len(value) > 256 {
		return false
	}
	var hasLower, hasUpper, hasDigit, hasSymbol bool
	digitCount := 0
	onlyWordChars := true
	for i := 0; i < len(value); i++ {
		c := value[i]
		if c <= ' ' || c >= 0x7f {
			return false
		}
		if c == '/' || c == '\\' {
			return false
		}
		switch {
		case c >= 'a' && c <= 'z':
			hasLower = true
		case c >= 'A' && c <= 'Z':
			hasUpper = true
		case c >= '0' && c <= '9':
			hasDigit = true
			digitCount++
		default:
			hasSymbol = true
			if c != '_' && c != '-' {
				onlyWordChars = false
			}
		}
	}
	if placeholderPattern.MatchString(value) {
		return false
	}
	if uuidPattern.MatchString(value) || hexPattern.MatchString(value) {
		return false
	}
	if uriPattern.MatchString(value) {
		return false
	}
	if strings.ContainsRune(value, '@') && tokenEmailPattern.MatchString(value) {
		return false
	}
	if filenamePattern.MatchString(value) ||
		versionIDPattern.MatchString(value) ||
		modelIDPattern.MatchString(value) ||
		ordinaryTokenPattern.MatchString(value) {
		return false
	}
	if !hasSymbol && (len(value) < 24 || digitCount < 4) {
		return false
	}
	classes := 0
	if hasLower {
		classes++
	}
	if hasUpper {
		classes++
	}
	if hasDigit {
		classes++
	}
	if hasSymbol {
		classes++
	}
	if len(value) < 16 {
		return classes == 4 && shannonEntropy(value) >= 2.8
	}
	if onlyWordChars && countIdentifierWords(value) >= 3 {
		return false
	}
	return classes >= 3 && shannonEntropy(value) >= 3.4
}

// countIdentifierWords mirrors Python's re.split(r"[_-]|(?<=[a-z])(?=[A-Z])|[0-9]+", value)
// and counts segments of length >= 3 so camelCase/snake_case code identifiers
// are not mistaken for random secrets.
func countIdentifierWords(value string) int {
	words := 0
	segLen := 0
	flush := func() {
		if segLen >= 3 {
			words++
		}
		segLen = 0
	}
	for i := 0; i < len(value); i++ {
		c := value[i]
		if c == '_' || c == '-' || (c >= '0' && c <= '9') {
			flush()
			continue
		}
		if i > 0 && c >= 'A' && c <= 'Z' && value[i-1] >= 'a' && value[i-1] <= 'z' {
			flush()
		}
		segLen++
	}
	flush()
	return words
}
