package apicompat

import (
	"regexp"
	"strings"

	"github.com/tidwall/gjson"
)

// Codex sends ambient context (browser_tabs, terminal_info, ...) as a
// function_call_output in the reserved "agent" namespace without call_id; the
// name is derived from an opaque client key. Responses upstreams take it
// natively. Chat Completions and Anthropic have no standalone tool output, so
// the converters render it the way Codex itself does when tool-output context
// is disabled: a user text <external_{name}>{output}</external_{name}>.
var codexAgentContextNamePattern = regexp.MustCompile(`^[A-Za-z0-9_]{1,128}$`)

func isCodexAgentContext(itemType, namespace, callID, name string) bool {
	return itemType == "function_call_output" && namespace == "agent" &&
		strings.TrimSpace(callID) == "" && codexAgentContextNamePattern.MatchString(name)
}

// IsCodexAgentContextOutput identifies standalone Codex context on the wire.
func IsCodexAgentContextOutput(item gjson.Result) bool {
	if item.Get("type").String() != "function_call_output" || item.Get("namespace").String() != "agent" {
		return false
	}
	seen := make(map[string]struct{})
	valid := true
	item.ForEach(func(key, value gjson.Result) bool {
		name := key.String()
		if _, duplicate := seen[name]; duplicate {
			valid = false
			return false
		}
		seen[name] = struct{}{}
		switch name {
		case "type", "namespace", "call_id", "name", "output":
			valid = value.Type == gjson.String
		}
		return valid
	})
	return valid && item.Get("output").Type == gjson.String &&
		isCodexAgentContext(item.Get("type").String(), item.Get("namespace").String(), item.Get("call_id").String(), item.Get("name").String())
}

// IsCodexAgentContextOutputMap applies the same classification to decoded input.
func IsCodexAgentContextOutputMap(item map[string]any) bool {
	itemType, _ := item["type"].(string)
	namespace, _ := item["namespace"].(string)
	name, _ := item["name"].(string)
	callID, callIDIsString := item["call_id"].(string)
	if _, hasCallID := item["call_id"]; hasCallID && !callIDIsString {
		return false
	}
	_, outputIsText := item["output"].(string)
	return outputIsText && isCodexAgentContext(itemType, namespace, callID, name)
}

// CodexAgentContextText renders standalone context for protocols without it.
func CodexAgentContextText(name, output string) string {
	return "<external_" + name + ">" + output + "</external_" + name + ">"
}
