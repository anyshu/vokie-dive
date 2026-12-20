package fastpath

import (
	"reflect"
	"testing"

	"vokie-dive/go-gateway/internal/protocol"
)

func mockCalculatorElements() []protocol.UIElement {
	return []protocol.UIElement{
		{ID: 1, Source: "ax", Role: "button", Text: "边栏"},
		{ID: 2, Source: "ax", Role: "button", Text: "转换"},
		{ID: 3, Source: "ax", Role: "button", Text: "基本"},
		{ID: 7, Source: "ax", Role: "button", Text: "全部清除"},
		{ID: 8, Source: "ax", Role: "button", Text: "正负"},
		{ID: 9, Source: "ax", Role: "button", Text: "百分比"},
		{ID: 10, Source: "ax", Role: "button", Text: "除"},
		{ID: 11, Source: "ax", Role: "button", Text: "7"},
		{ID: 12, Source: "ax", Role: "button", Text: "8"},
		{ID: 13, Source: "ax", Role: "button", Text: "9"},
		{ID: 14, Source: "ax", Role: "button", Text: "乘"},
		{ID: 15, Source: "ax", Role: "button", Text: "4"},
		{ID: 16, Source: "ax", Role: "button", Text: "5"},
		{ID: 17, Source: "ax", Role: "button", Text: "6"},
		{ID: 18, Source: "ax", Role: "button", Text: "减"},
		{ID: 19, Source: "ax", Role: "button", Text: "1"},
		{ID: 20, Source: "ax", Role: "button", Text: "2"},
		{ID: 21, Source: "ax", Role: "button", Text: "3"},
		{ID: 22, Source: "ax", Role: "button", Text: "加"},
		{ID: 23, Source: "ax", Role: "button", Text: "0"},
		{ID: 24, Source: "ax", Role: "button", Text: "点"},
		{ID: 25, Source: "ax", Role: "button", Text: "等于"},
	}
}

func TestCompileCalculatorSequence(t *testing.T) {
	els := mockCalculatorElements()

	tests := []struct {
		name         string
		goal         string
		frontmostApp string
		wantMatch    bool
		wantIDs      []int
		wantExpected string
		wantClear    bool
	}{
		{
			name:         "arabic_100_minus_20",
			goal:         "100 - 20",
			frontmostApp: "计算器",
			wantMatch:    true,
			wantIDs:      []int{7, 19, 23, 23, 18, 20, 23, 25},
			wantExpected: "80",
		},
		{
			name:         "arabic_100_minus_50_minus_20",
			goal:         "100 - 50 - 20",
			frontmostApp: "Calculator",
			wantMatch:    true,
			wantIDs:      []int{7, 19, 23, 23, 18, 16, 23, 18, 20, 23, 25},
			wantExpected: "30",
		},
		{
			name:         "zh_100_minus_20_question",
			goal:         "一百减二十等于几？",
			frontmostApp: "计算器",
			wantMatch:    true,
			wantIDs:      []int{7, 19, 23, 23, 18, 20, 23, 25},
			wantExpected: "80",
		},
		{
			name:         "compound_open_clear_arithmetic",
			goal:         "打开计算器。帮我把先把它清零。然后。做一个算术。一百减二十等于几？",
			frontmostApp: "计算器",
			wantMatch:    true,
			wantIDs:      []int{7, 19, 23, 23, 18, 20, 23, 25},
			wantExpected: "80",
		},
		{
			name:         "zh_100_plus_50_minus_20",
			goal:         "计算一百加五十减二十等于几。",
			frontmostApp: "计算器",
			wantMatch:    true,
			wantIDs:      []int{7, 19, 23, 23, 22, 16, 23, 18, 20, 23, 25},
			wantExpected: "130",
		},
		{
			name:         "arabic_1000_minus_250_plus_35",
			goal:         "1000 - 250 + 35",
			frontmostApp: "计算器",
			wantMatch:    true,
			wantIDs:      []int{7, 19, 23, 23, 23, 18, 20, 16, 23, 22, 21, 16, 25},
			wantExpected: "785",
		},
		{
			name:         "zh_1000_minus_250_plus_35",
			goal:         "计算一千减二百五十加三十五等于几",
			frontmostApp: "计算器",
			wantMatch:    true,
			wantIDs:      []int{7, 19, 23, 23, 23, 18, 20, 16, 23, 22, 21, 16, 25},
			wantExpected: "785",
		},
		{
			name:         "continuation_minus_20_no_ac",
			goal:         "再减二十",
			frontmostApp: "计算器",
			wantMatch:    true,
			wantIDs:      []int{18, 20, 23, 25},
			wantExpected: "",
		},
		{
			name:         "clear_and_7_plus_8",
			goal:         "在计算器里先点击清除键(AC或C)归零，再依次点击 7、加、8、等于",
			frontmostApp: "计算器",
			wantMatch:    true,
			wantIDs:      []int{7, 11, 22, 12, 25},
			wantExpected: "15",
		},
		{
			name:         "clear_only",
			goal:         "把计算器清零",
			frontmostApp: "计算器",
			wantMatch:    true,
			wantIDs:      []int{7},
			wantExpected: "",
			wantClear:    true,
		},
		{
			name:         "decimal_3_14_times_2",
			goal:         "三点一四乘二",
			frontmostApp: "计算器",
			wantMatch:    true,
			wantIDs:      []int{7, 21, 24, 19, 15, 14, 20, 25},
			wantExpected: "6.28",
		},
		{
			name:         "non_arithmetic_mode_switch_rejected",
			goal:         "切换科学模式",
			frontmostApp: "计算器",
			wantMatch:    false,
		},
		{
			name:         "non_calculator_app_rejected",
			goal:         "100 - 20",
			frontmostApp: "TextEdit",
			wantMatch:    false,
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			plan, ok := CompileCalculatorSequence(tc.goal, tc.frontmostApp, els)
			if ok != tc.wantMatch {
				t.Fatalf("CompileCalculatorSequence(%q) ok=%v, want %v (plan=%+v)", tc.goal, ok, tc.wantMatch, plan)
			}
			if !tc.wantMatch {
				return
			}
			if !reflect.DeepEqual(plan.ButtonIDs, tc.wantIDs) {
				t.Fatalf("ButtonIDs = %v, want %v", plan.ButtonIDs, tc.wantIDs)
			}
			if plan.Expected != tc.wantExpected {
				t.Fatalf("Expected = %q, want %q", plan.Expected, tc.wantExpected)
			}
			if plan.ClearOnly != tc.wantClear {
				t.Fatalf("ClearOnly = %v, want %v", plan.ClearOnly, tc.wantClear)
			}
		})
	}
}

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
