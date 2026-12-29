package clipboard

import (
	"strings"
	"testing"
)

func TestTimeAuditSecretDetection(t *testing.T) {
	positives := map[string]string{
		"bitlocker standalone":     "123456-234567-345678-456789-567890-678901-789012-890123",
		"bitlocker inline":         "BitLocker Recovery Key: 123456-234567-345678-456789-567890-678901-789012-890123",
		"password assignment":      `password=Tr0ub4dor&3x!`,
		"passwd colon":             `passwd: V7@qM2!nR8#pL5$z`,
		"secret assignment":        `secret="Ab3!cD9$eF4@gH8#"`,
		"token assignment":         `token=V7qM2nR8pL5zAb3cD9eF4gH8`,
		"api_key assignment":       `备注 API_KEY="Ab3!cD9$eF4@gH8#"`,
		"json client_secret":       `配置 {"client_secret": "Ab3!cD9$eF4@gH8#"}`,
		"bearer token in note":     `Bearer V7qM2nR8pL5zAb3cD9eF4gH8 使用说明`,
		"google api key":           "AIzaSyD-9xK2mP7qR4vW8zB3nF6jL1cT0yH5",
		"short github pat in note": "发给同事的说明：ghp_aB3dE5fG7hJ9kL2mN4pQ6rS8 有效",
		"pem private key":          "备注\n-----BEGIN PRIVATE KEY-----\nQUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo=\n-----END PRIVATE KEY-----",
		"pem rsa private key":      "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA",
		"standalone 16ch password": "V7@qM2!nR8#pL5$z",
		"standalone 8ch password":  "aB3$xY7!",
		"standalone 12ch password": "P@ssw0rd2024",
		"password with dot ext":    "Abc123!x.pdf",
		"standalone 24ch token":    "x9K2mP7qR4vW8zB3nF6jL1cT",
	}
	for name, value := range positives {
		if !ContainsSecret(value) {
			t.Errorf("positive %q (%q): ContainsSecret = false, want true", name, value)
		}
	}

	negatives := map[string]string{
		"ordinary chinese prose":  "会议改到明天下午 3 点，在 A 栋 5 楼会议室，辛苦大家准时参加。",
		"ordinary english prose":  "This is ordinary English copied from a page.",
		"python function":         "def process_request(user_id): return user_id",
		"uuid":                    "123e4567-e89b-12d3-a456-426614174000",
		"sha256 hex":              strings.Repeat("a", 64),
		"placeholder api_key":     "API_KEY=your_api_key_here",
		"placeholder in note":     "配置里用 API_KEY=your_api_key_here 替换占位值",
		"dotted function call":    `备注 API_KEY=os.environ.get("API_TOKEN")`,
		"powershell env var":      "API_KEY=$env:OpenAI_Prod_Key",
		"node env var":            "ACCESS_TOKEN=process.env.AccessTokenV2",
		"camelCase constant":      "KEY_STYLE=AuthTokenV2",
		"docs url":                "参考 https://example.invalid/docs?mode=search",
		"filename":                "report-2026-09-24.pdf",
		"model identifier":        "Qwen2.5-7B-Instruct",
		"version identifier":      "Release-v2.0.1",
		"token filename suffix":   "ghp_aB3dE5fG7hJ9kL2mN4pQ6rS8.txt",
		"chinese prefix nonascii": "密钥V7@qM2!nR8#pL5$z",
		"short otp":               "验证码 849201",
	}
	for name, value := range negatives {
		if ContainsSecret(value) {
			t.Errorf("negative %q (%q): ContainsSecret = true, want false", name, value)
		}
	}
}
