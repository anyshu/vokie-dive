package redact

import (
	"regexp"
	"strings"
)

const (
	Placeholder = "<REDACTED>"
	MaxScan     = 65536
)

var (
	// Linear-time credential & API key redaction (100% parity with Round 7 python/redact.py + spoken passwords)
	reBearer      = regexp.MustCompile(`(?i)(Bearer\s+)[A-Za-z0-9._\-+/=]{8,}`)
	reBasic       = regexp.MustCompile(`(?i)(Basic\s+)[A-Za-z0-9+/=]{8,}`)
	reSkToken     = regexp.MustCompile(`\bsk-[A-Za-z0-9_\-]{12,}`)
	reURLQuery    = regexp.MustCompile(`(?i)([?&](?:api_key|apikey|token|access_token|key|secret)=)[^&\s"'#]+`)
	reGenericKey  = regexp.MustCompile(`(?i)((?:api[_\-]?key|access[_\-]?token|auth[_\-]?token|token|secret|password|passwd|pwd)\s*[:=]\s*["']?)[^\s"',;]{4,}`)
	reURLAuth     = regexp.MustCompile(`(https?://)[^/@\s]+:[^/@\s]+@`)
	reSpokenPwdZH = regexp.MustCompile(`((?:输入密码|填写?密码|密码是|登录密码|口令是)\s*[:：]?\s*)([^\s，。！？,!?；;]{2,})`)
	reSpokenPwdEN = regexp.MustCompile(`(?i)((?:password\s+is|enter\s+password|type\s+password|my\s+password)\s*[:=]?\s*)([^\s,.!?;]{2,})`)
)

// Text scrubs API tokens, bearer/basic headers, query secrets, key=value secrets, URL basic auth, and spoken passwords.
// Bounded to MaxScan bytes to guarantee linear-time safety on large payloads.
func Text(s string) string {
	if s == "" {
		return ""
	}
	if len(s) > MaxScan {
		s = s[:MaxScan]
	}
	out := reBearer.ReplaceAllString(s, "${1}"+Placeholder)
	out = reBasic.ReplaceAllString(out, "${1}"+Placeholder)
	out = reSkToken.ReplaceAllString(out, Placeholder)
	out = reURLQuery.ReplaceAllString(out, "${1}"+Placeholder)
	out = reGenericKey.ReplaceAllString(out, "${1}"+Placeholder)
	out = reURLAuth.ReplaceAllString(out, "${1}"+Placeholder+"@")
	out = reSpokenPwdZH.ReplaceAllString(out, "${1}"+Placeholder)
	out = reSpokenPwdEN.ReplaceAllString(out, "${1}"+Placeholder)
	return out
}

// MaskAPIKey returns a safe preview such as "sk-8um…hZRr".
func MaskAPIKey(key string) string {
	k := strings.TrimSpace(key)
	if k == "" {
		return ""
	}
	if len(k) <= 8 {
		return Placeholder
	}
	return k[:6] + "…" + k[len(k)-4:]
}

// HasSpokenPassword reports whether an utterance appears to dictate a password literal.
func HasSpokenPassword(s string) bool {
	return reSpokenPwdZH.MatchString(s) || reSpokenPwdEN.MatchString(s)
}

// Any recursively scrubs string values inside JSON-like maps/slices.
func Any(v any) any {
	switch x := v.(type) {
	case string:
		return Text(x)
	case []any:
		out := make([]any, len(x))
		for i, item := range x {
			out[i] = Any(item)
		}
		return out
	case []string:
		out := make([]string, len(x))
		for i, item := range x {
			out[i] = Text(item)
		}
		return out
	case map[string]any:
		out := make(map[string]any, len(x))
		for k, val := range x {
			lk := strings.ToLower(k)
			if lk == "api_key" || lk == "apikey" || lk == "authorization" || lk == "password" || lk == "secret" || lk == "token" || lk == "access_token" {
				if sv, ok := val.(string); ok && strings.TrimSpace(sv) != "" {
					out[k] = Placeholder
					continue
				}
			}
			out[k] = Any(val)
		}
		return out
	default:
		return v
	}
}
