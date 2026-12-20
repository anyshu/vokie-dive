package fastpath

import (
	"fmt"
	"math"
	"regexp"
	"strconv"
	"strings"
	"unicode"

	"vokie-dive/go-gateway/internal/protocol"
)

// CalcPlan describes a deterministic compiled Calculator button-press sequence.
type CalcPlan struct {
	Matched    bool
	Tokens     []string
	ButtonIDs  []int
	Expression string
	Expected   string
	ClearOnly  bool
}

var (
	reStandaloneAC = regexp.MustCompile(`(?i)(?:^|[^a-z])ac(?:$|[^a-z])`)
	calcRejectCues = []string{
		"模式", "科学", "程序员", "边栏", "历史", "关闭", "退出", "最小化", "在哪", "位置",
	}
	calcClearPhrases = []string{
		"先点击清除键(ac或c)归零",
		"先点击清除键（ac或c）归零",
		"先按清除键(ac或c)",
		"先按清除键（ac或c）",
		"先点击清除键",
		"把计算器数据归零",
		"把计算器清零",
		"把计算器归零",
		"先把它清零",
		"全部清除",
		"先清零",
		"清零",
		"归零",
		"清空",
		"清除",
	}
	calcFillerPhrases = []string{
		"打开计算器", "使用计算器", "用计算器", "在计算器里", "在计算器中", "在计算器上", "在计算器", "计算器中", "计算器里", "计算器上", "计算器",
		"做一个算术", "做个算术", "帮我计算", "帮我算一下", "帮我算", "帮我把", "帮我",
		"输入并计算", "并计算", "算一下", "再依次点击", "依次点击", "依次输入", "依次按",
		"然后再", "然后", "接着点击", "再点击", "并点击", "并按下", "按下", "点击", "按一下", "输入",
		"等于几", "等于多少", "是多少", "的结果", "结果", "按键", "按钮", "键", "计算", "算术",
		"使用", "麻烦", "请", "把", "它", "再", "先", "按", "并", "的",
	}
)

// IsCalculatorApp reports whether app refers to macOS Calculator.
func IsCalculatorApp(app string) bool {
	l := strings.ToLower(strings.TrimSpace(app))
	if l == "" {
		return false
	}
	return l == "计算器" || l == "calculator" || strings.Contains(l, "calculator") || strings.Contains(l, "计算器")
}

// WantsCalculatorApp reports whether goal explicitly asks to open or use Calculator.
func WantsCalculatorApp(goal string) bool {
	l := strings.ToLower(strings.TrimSpace(goal))
	return strings.Contains(goal, "打开计算器") ||
		strings.Contains(goal, "在计算器") ||
		strings.Contains(l, "open calculator") ||
		strings.Contains(l, "in calculator")
}

// CompileCalculatorSequence deterministically compiles a Chinese/English arithmetic goal
// into an atomic Calculator button ID sequence and expected numeric display value.
func CompileCalculatorSequence(goal, frontmostApp string, uiElements []protocol.UIElement) (CalcPlan, bool) {
	if !IsCalculatorApp(frontmostApp) {
		return CalcPlan{}, false
	}
	trimmedGoal := strings.TrimSpace(goal)
	if trimmedGoal == "" {
		return CalcPlan{}, false
	}
	for _, reject := range calcRejectCues {
		if strings.Contains(trimmedGoal, reject) {
			return CalcPlan{}, false
		}
	}

	work := strings.ToLower(trimmedGoal)
	hasClear := false
	for _, phrase := range calcClearPhrases {
		if strings.Contains(work, phrase) {
			hasClear = true
			work = strings.ReplaceAll(work, phrase, " ")
		}
	}
	if reStandaloneAC.MatchString(work) {
		hasClear = true
		work = reStandaloneAC.ReplaceAllString(work, " ")
	}

	// Replace sentence punctuation (preserving '.' for decimal numbers) with spaces.
	work = strings.Map(func(r rune) rune {
		switch r {
		case '。', '，', '、', '？', '！', ',', '?', '!', ';', '；', ':', '：', '（', '）', '(', ')':
			return ' '
		default:
			return r
		}
	}, work)

	for _, filler := range calcFillerPhrases {
		work = strings.ReplaceAll(work, filler, " ")
	}
	work = strings.TrimSpace(strings.TrimRight(work, "."))

	buttons := indexCalculatorButtons(uiElements)

	if work == "" {
		if !hasClear {
			return CalcPlan{}, false
		}
		acID := lookupCalcButton(buttons, "AC")
		if acID <= 0 {
			return CalcPlan{}, false
		}
		return CalcPlan{
			Matched:    true,
			Tokens:     []string{"AC"},
			ButtonIDs:  []int{acID},
			Expression: "AC",
			ClearOnly:  true,
		}, true
	}

	rawTokens, ok := tokenizeCalcExpr(work)
	if !ok || len(rawTokens) == 0 {
		return CalcPlan{}, false
	}

	startsWithOp := isCalcBinaryOp(rawTokens[0])
	hasBinaryOp := false
	prevWasOp := startsWithOp
	if startsWithOp {
		prevWasOp = true
	} else if !isCalcNumberToken(rawTokens[0]) {
		return CalcPlan{}, false
	}

	for i := 0; i < len(rawTokens); i++ {
		tok := rawTokens[i]
		switch {
		case isCalcBinaryOp(tok):
			if i > 0 && prevWasOp {
				return CalcPlan{}, false
			}
			hasBinaryOp = true
			prevWasOp = true
		case tok == "%":
			if i == 0 || prevWasOp {
				return CalcPlan{}, false
			}
			prevWasOp = false
		case tok == "=":
			if prevWasOp || i != len(rawTokens)-1 {
				return CalcPlan{}, false
			}
		case isCalcNumberToken(tok):
			if i > 0 && !prevWasOp {
				return CalcPlan{}, false
			}
			prevWasOp = false
		default:
			return CalcPlan{}, false
		}
	}

	if !hasBinaryOp || prevWasOp {
		return CalcPlan{}, false
	}

	exprTokens := append([]string(nil), rawTokens...)
	if exprTokens[len(exprTokens)-1] == "=" {
		exprTokens = exprTokens[:len(exprTokens)-1]
	}
	if len(exprTokens) == 0 {
		return CalcPlan{}, false
	}
	expression := strings.Join(exprTokens, " ")

	finalTokens := append([]string(nil), exprTokens...)
	finalTokens = append(finalTokens, "=")

	expected := ""
	if !startsWithOp {
		val, evalOK := evalCalcTokens(exprTokens)
		if !evalOK {
			return CalcPlan{}, false
		}
		expected = val
	}

	var buttonIDs []int
	var planTokens []string
	if !startsWithOp {
		acID := lookupCalcButton(buttons, "AC")
		if acID <= 0 {
			return CalcPlan{}, false
		}
		buttonIDs = append(buttonIDs, acID)
		planTokens = append(planTokens, "AC")
	}

	for _, tok := range finalTokens {
		planTokens = append(planTokens, tok)
		if isCalcNumberToken(tok) {
			for _, ch := range tok {
				bid := lookupCalcButton(buttons, string(ch))
				if bid <= 0 {
					return CalcPlan{}, false
				}
				buttonIDs = append(buttonIDs, bid)
			}
		} else {
			bid := lookupCalcButton(buttons, tok)
			if bid <= 0 {
				return CalcPlan{}, false
			}
			buttonIDs = append(buttonIDs, bid)
		}
	}

	return CalcPlan{
		Matched:    true,
		Tokens:     planTokens,
		ButtonIDs:  buttonIDs,
		Expression: expression,
		Expected:   expected,
	}, true
}

func indexCalculatorButtons(uiElements []protocol.UIElement) map[string]int {
	// Priority order: exact label map for Calculator AX buttons.
	buttons := make(map[string]int)
	acPriority := 0
	for _, el := range uiElements {
		if el.ID <= 0 || el.Source == "ocr" {
			continue
		}
		roleLower := strings.ToLower(strings.TrimSpace(el.Role))
		if roleLower == "text" || roleLower == "axstatictext" {
			continue
		}
		label := strings.TrimSpace(el.Text)
		if label == "" {
			continue
		}
		lower := strings.ToLower(label)
		switch lower {
		case "全部清除", "ac", "all clear":
			if acPriority < 2 {
				buttons["AC"] = el.ID
				acPriority = 2
			}
		case "清除", "c", "clear":
			if acPriority < 1 {
				buttons["AC"] = el.ID
				acPriority = 1
			}
		case "0", "1", "2", "3", "4", "5", "6", "7", "8", "9":
			if _, exists := buttons[label]; !exists {
				buttons[label] = el.ID
			}
		case ".", "点", "小数点":
			if _, exists := buttons["."]; !exists {
				buttons["."] = el.ID
			}
		case "+", "＋", "加":
			if _, exists := buttons["+"]; !exists {
				buttons["+"] = el.ID
			}
		case "-", "－", "−", "—", "减":
			if _, exists := buttons["-"]; !exists {
				buttons["-"] = el.ID
			}
		case "*", "×", "乘":
			if _, exists := buttons["*"]; !exists {
				buttons["*"] = el.ID
			}
		case "/", "÷", "除":
			if _, exists := buttons["/"]; !exists {
				buttons["/"] = el.ID
			}
		case "%", "百分比":
			if _, exists := buttons["%"]; !exists {
				buttons["%"] = el.ID
			}
		case "=", "＝", "等于":
			if _, exists := buttons["="]; !exists {
				buttons["="] = el.ID
			}
		}
	}
	return buttons
}

func lookupCalcButton(buttons map[string]int, key string) int {
	return buttons[key]
}

func tokenizeCalcExpr(work string) ([]string, bool) {
	var tokens []string
	i := 0
	for i < len(work) {
		r, size := decodeRuneAt(work, i)
		if unicode.IsSpace(r) {
			i += size
			continue
		}

		// Multi-rune Chinese operators
		rest := work[i:]
		switch {
		case strings.HasPrefix(rest, "加上"):
			tokens = append(tokens, "+")
			i += len("加上")
			continue
		case strings.HasPrefix(rest, "加"):
			tokens = append(tokens, "+")
			i += len("加")
			continue
		case strings.HasPrefix(rest, "减去"):
			tokens = append(tokens, "-")
			i += len("减去")
			continue
		case strings.HasPrefix(rest, "减"):
			tokens = append(tokens, "-")
			i += len("减")
			continue
		case strings.HasPrefix(rest, "乘以"):
			tokens = append(tokens, "*")
			i += len("乘以")
			continue
		case strings.HasPrefix(rest, "乘上"):
			tokens = append(tokens, "*")
			i += len("乘上")
			continue
		case strings.HasPrefix(rest, "乘"):
			tokens = append(tokens, "*")
			i += len("乘")
			continue
		case strings.HasPrefix(rest, "除以"):
			tokens = append(tokens, "/")
			i += len("除以")
			continue
		case strings.HasPrefix(rest, "除"):
			tokens = append(tokens, "/")
			i += len("除")
			continue
		case strings.HasPrefix(rest, "等于"):
			tokens = append(tokens, "=")
			i += len("等于")
			continue
		case strings.HasPrefix(rest, "百分比"):
			tokens = append(tokens, "%")
			i += len("百分比")
			continue
		}

		// Arabic number
		if r >= '0' && r <= '9' {
			start := i
			hasDot := false
			for i < len(work) {
				c := work[i]
				if c >= '0' && c <= '9' {
					i++
					continue
				}
				if c == '.' && !hasDot && i+1 < len(work) && work[i+1] >= '0' && work[i+1] <= '9' {
					hasDot = true
					i++
					continue
				}
				break
			}
			tokens = append(tokens, work[start:i])
			continue
		}

		// Chinese number
		if isChineseNumRune(r) {
			start := i
			for i < len(work) {
				nr, nsz := decodeRuneAt(work, i)
				if !isChineseNumRune(nr) {
					break
				}
				i += nsz
			}
			numStr, ok := parseChineseNumber(work[start:i])
			if !ok {
				return nil, false
			}
			tokens = append(tokens, numStr)
			continue
		}

		// Single-rune operators
		switch r {
		case '+', '＋':
			tokens = append(tokens, "+")
			i += size
		case '-', '－', '—', '−':
			tokens = append(tokens, "-")
			i += size
		case '*', '×', 'x', 'X':
			tokens = append(tokens, "*")
			i += size
		case '/', '÷':
			tokens = append(tokens, "/")
			i += size
		case '%':
			tokens = append(tokens, "%")
			i += size
		case '=', '＝':
			tokens = append(tokens, "=")
			i += size
		default:
			return nil, false
		}
	}
	return tokens, true
}

func decodeRuneAt(s string, idx int) (rune, int) {
	for _, r := range s[idx:] {
		return r, len(string(r))
	}
	return 0, 0
}

func isChineseNumRune(r rune) bool {
	switch r {
	case '零', '〇', '一', '二', '三', '四', '五', '六', '七', '八', '九', '两',
		'十', '百', '千', '万', '亿', '点':
		return true
	default:
		return false
	}
}

func zhDigit(r rune) (int64, bool) {
	switch r {
	case '零', '〇':
		return 0, true
	case '一':
		return 1, true
	case '二', '两':
		return 2, true
	case '三':
		return 3, true
	case '四':
		return 4, true
	case '五':
		return 5, true
	case '六':
		return 6, true
	case '七':
		return 7, true
	case '八':
		return 8, true
	case '九':
		return 9, true
	default:
		return 0, false
	}
}

func parseChineseNumber(s string) (string, bool) {
	if s == "" {
		return "", false
	}
	if strings.Count(s, "点") > 1 {
		return "", false
	}
	parts := strings.SplitN(s, "点", 2)
	intPart := parts[0]
	if intPart == "" {
		return "", false
	}

	intVal, ok := parseChineseInt(intPart)
	if !ok {
		return "", false
	}
	if len(parts) == 1 {
		return intVal, true
	}
	fracPart := parts[1]
	if fracPart == "" {
		return "", false
	}
	var fb strings.Builder
	for _, r := range fracPart {
		d, dok := zhDigit(r)
		if !dok {
			return "", false
		}
		fb.WriteByte(byte('0' + d))
	}
	return intVal + "." + fb.String(), true
}

func parseChineseInt(s string) (string, bool) {
	runes := []rune(s)
	hasUnit := false
	for _, r := range runes {
		switch r {
		case '十', '百', '千', '万', '亿':
			hasUnit = true
		}
	}
	if !hasUnit {
		var b strings.Builder
		for _, r := range runes {
			d, ok := zhDigit(r)
			if !ok {
				return "", false
			}
			b.WriteByte(byte('0' + d))
		}
		res := strings.TrimLeft(b.String(), "0")
		if res == "" {
			return "0", true
		}
		return res, true
	}

	var total, section, num int64
	hasNum := false
	for _, r := range runes {
		if d, ok := zhDigit(r); ok {
			num = d
			hasNum = true
			continue
		}
		switch r {
		case '十':
			if !hasNum {
				num = 1
			}
			section += num * 10
			num = 0
			hasNum = false
		case '百':
			if !hasNum {
				num = 1
			}
			section += num * 100
			num = 0
			hasNum = false
		case '千':
			if !hasNum {
				num = 1
			}
			section += num * 1000
			num = 0
			hasNum = false
		case '万':
			section += num
			if section == 0 {
				section = 1
			}
			total += section * 10000
			section = 0
			num = 0
			hasNum = false
		case '亿':
			section += num
			if section == 0 {
				section = 1
			}
			total += section * 100000000
			section = 0
			num = 0
			hasNum = false
		default:
			return "", false
		}
	}
	return strconv.FormatInt(total+section+num, 10), true
}

func isCalcBinaryOp(tok string) bool {
	return tok == "+" || tok == "-" || tok == "*" || tok == "/"
}

func isCalcNumberToken(tok string) bool {
	if tok == "" {
		return false
	}
	_, err := strconv.ParseFloat(tok, 64)
	return err == nil
}

func evalCalcTokens(tokens []string) (string, bool) {
	if len(tokens) == 0 {
		return "", false
	}
	var vals []float64
	var ops []string
	for i := 0; i < len(tokens); i++ {
		tok := tokens[i]
		if tok == "%" {
			if len(vals) == 0 {
				return "", false
			}
			vals[len(vals)-1] /= 100.0
			continue
		}
		if isCalcBinaryOp(tok) {
			ops = append(ops, tok)
			continue
		}
		f, err := strconv.ParseFloat(tok, 64)
		if err != nil {
			return "", false
		}
		vals = append(vals, f)
	}
	if len(vals) == 0 || len(vals) != len(ops)+1 {
		return "", false
	}

	// Pass 1: * and /
	reducedVals := []float64{vals[0]}
	var reducedOps []string
	for i, op := range ops {
		rhs := vals[i+1]
		switch op {
		case "*":
			reducedVals[len(reducedVals)-1] *= rhs
		case "/":
			if math.Abs(rhs) < 1e-12 {
				return "", false
			}
			reducedVals[len(reducedVals)-1] /= rhs
		default:
			reducedOps = append(reducedOps, op)
			reducedVals = append(reducedVals, rhs)
		}
	}

	// Pass 2: + and -
	res := reducedVals[0]
	for i, op := range reducedOps {
		switch op {
		case "+":
			res += reducedVals[i+1]
		case "-":
			res -= reducedVals[i+1]
		}
	}

	if math.IsNaN(res) || math.IsInf(res, 0) {
		return "", false
	}
	rounded := math.Round(res*1e8) / 1e8
	if math.Abs(rounded) < 1e-12 {
		rounded = 0
	}
	if math.Abs(rounded-math.Round(rounded)) < 1e-9 {
		return fmt.Sprintf("%.0f", math.Round(rounded)), true
	}
	formatted := strconv.FormatFloat(rounded, 'f', 8, 64)
	formatted = strings.TrimRight(formatted, "0")
	formatted = strings.TrimRight(formatted, ".")
	return formatted, true
}
