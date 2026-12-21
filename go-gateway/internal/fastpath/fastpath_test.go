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

func TestOpenAppRejectsCompoundCommandsAndFragments(t *testing.T) {
	eng := NewEngine()
	rejected := []string{
		"打开浏览器播放凡人修仙传",
		"打开浏览器，播放《凡人修仙传》",
		"打开谷歌浏览器搜索特朗普",
		"打开浏",
	}
	for _, u := range rejected {
		res := eng.Match(u, "Finder", "command")
		if res.Matched {
			t.Fatalf("expected Match(%q) to be rejected (Matched=false), got %+v", u, res)
		}
	}

	accepted := []string{
		"打开浏览器",
		"帮我打开计算器",
		"打开Google Chrome",
	}
	for _, u := range accepted {
		res := eng.Match(u, "Finder", "command")
		if !res.Matched {
			t.Fatalf("expected Match(%q) to be accepted (Matched=true), got %+v", u, res)
		}
	}
}
