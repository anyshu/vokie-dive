package fastpath

import "testing"

func TestUtteranceMentionsApp(t *testing.T) {
	if !UtteranceMentionsApp("打开计算器计算100-20", "Calculator") {
		t.Fatalf("expected UtteranceMentionsApp to match Chinese alias 计算器 -> Calculator")
	}
	if !UtteranceMentionsApp("open calculator and compute 7+8", "Calculator") {
		t.Fatalf("expected UtteranceMentionsApp to match English Calculator")
	}
	if UtteranceMentionsApp("打开备忘录", "Calculator") {
		t.Fatalf("expected UtteranceMentionsApp false for Notes vs Calculator")
	}
}
