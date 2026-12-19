package protocol

// Session modes matching docs/skydive-live-gateway/03-v3-architecture-and-protocol-spec.md
const (
	ModeCommand   = "command"
	ModeCoWriting = "co_writing"
	ModeDictation = "dictation"
	ModeGuide     = "guide"
	ModeYielded   = "yielded"
)

// Director intents
const (
	IntentDictateAppend     = "dictate_append"
	IntentEditText          = "edit_text"
	IntentRewriteSelection  = "rewrite_selection"
	IntentAICompose         = "ai_compose"
	IntentGUIFast           = "gui_fast"
	IntentGUIGrounding      = "gui_grounding_needed"
	IntentScreenGuideOrQA   = "screen_guide_or_qa"
	IntentSavePreference    = "save_preference"
	IntentAmbientIgnore     = "ambient_ignore"
)

// OSFocusContext mirrors Swift's OSFocusContext struct.
type OSFocusContext struct {
	FrontmostApp       string `json:"frontmost_app"`
	FrontmostPID       int32  `json:"frontmost_pid"`
	WindowTitle        string `json:"window_title"`
	FocusedRole        string `json:"focused_role"`
	FocusedSubrole     string `json:"focused_subrole"`
	FocusedElementHash uint64 `json:"focused_element_hash"`
	IsEditable         bool   `json:"is_editable"`
	IsSingleLine       bool   `json:"is_single_line"`
	IsSecure           bool   `json:"is_secure"`
	SelectedRangeLoc   *int   `json:"selected_range_loc,omitempty"`
	SelectedRangeLen   *int   `json:"selected_range_len,omitempty"`
	SelectedText       string `json:"selected_text"`
	PrefixContext      string `json:"prefix_context"`
	SuffixContext      string `json:"suffix_context"`
	ActiveURL          string `json:"active_url"`
	HumanCursorXY      []int  `json:"human_cursor_xy,omitempty"`
}

// UIElement mirrors Swift's UIElement struct.
type UIElement struct {
	ID     int    `json:"id"`
	Source string `json:"source"`
	Role   string `json:"role"`
	Text   string `json:"text"`
	X      int    `json:"x"`
	Y      int    `json:"y"`
	W      int    `json:"w"`
	H      int    `json:"h"`
	Href   string `json:"href,omitempty"`
}

// ObservationResponse mirrors Swift's ObservationEnvelope.
type ObservationResponse struct {
	Type             string      `json:"type"`
	RequestID        string      `json:"request_id"`
	Error            string      `json:"error,omitempty"`
	ScreenshotPath   string      `json:"screenshot_path,omitempty"`
	RawScreenshot    string      `json:"raw_screenshot_path,omitempty"`
	ScreenshotB64    string      `json:"screenshot_b64,omitempty"`
	ROIB64           string      `json:"roi_b64,omitempty"`
	ActiveTiles      int         `json:"active_tiles"`
	StreamActive     bool        `json:"stream_active"`
	FrameAgeMs       int         `json:"frame_age_ms"`
	CaptureMode      string      `json:"capture_mode"`
	CaptureRect      []int       `json:"capture_rect"`
	FrontmostApp     string      `json:"frontmost_app"`
	WindowTitle      string      `json:"window_title"`
	ScreenWidth      int         `json:"screen_width"`
	ScreenHeight     int         `json:"screen_height"`
	InstalledApps    []string    `json:"installed_apps"`
	UIElements       []UIElement `json:"ui_elements"`
	OCRElements      []UIElement `json:"ocr_elements"`
	ObservationEpoch uint64      `json:"observation_epoch"`
	FrontmostPID     int32       `json:"frontmost_pid"`
	ActiveURL        string      `json:"active_url"`
	FrameDiffScore   float64     `json:"frame_diff_score"`
	DisplayID        uint32      `json:"display_id"`
}

// DirectorDecision is the strict single-line JSON output of LiveDirector (qwen4-35b-a3b).
type DirectorDecision struct {
	Intent          string   `json:"intent"`
	TargetText      string   `json:"target_text"`
	WriteMode       string   `json:"write_mode"`
	NextMode        string   `json:"next_mode"`
	Goal            string   `json:"goal"`
	Hotkey          []string `json:"hotkey"`
	ComposeDelegate bool     `json:"compose_delegate"`
	SourceModel     string   `json:"source_model,omitempty"`
	LatencyMs       int64    `json:"latency_ms,omitempty"`
	TTFTMs          int64    `json:"ttft_ms,omitempty"`
	CachedTokens    int      `json:"cached_tokens,omitempty"`
}

// SessionStateEvent is pushed downstream via /live/v1 to Swift.
type SessionStateEvent struct {
	Type                 string `json:"type"`
	Epoch                uint64 `json:"epoch"`
	SessionID            string `json:"session_id"`
	Mode                 string `json:"mode"`
	Badge                string `json:"badge"`
	ActiveApp            string `json:"active_app"`
	DocTitle             string `json:"doc_title"`
	SpeedProfile         string `json:"speed_profile"`
	SuppressLocalInstant bool   `json:"suppress_local_instant"`
	SoftHoldMs           int    `json:"soft_hold_ms"`
}

// HUDStateEvent preserves full Round 7 compatibility while adding v3 session metadata.
type HUDStateEvent struct {
	Type                string   `json:"type"`
	SpeechProb          float64  `json:"speech_prob"`
	InSpeech            bool     `json:"in_speech"`
	RunningTask         *string  `json:"running_task"`
	StepText            *string  `json:"step_text"`
	QueuedCount         int      `json:"queued_count"`
	QueuedPreview       []string `json:"queued_preview"`
	VoiceprintEnrolled  bool     `json:"voiceprint_enrolled"`
	VoiceprintArmed     bool     `json:"voiceprint_armed"`
	PendingConfirmation *string  `json:"pending_confirmation"`
	Cursorless          bool     `json:"cursorless"`
	DryRun              bool     `json:"dry_run"`
	ContinuousExecution bool     `json:"continuous_execution"`
	VoiceEngine         string   `json:"voice_engine"`
	SessionMode         string   `json:"session_mode"`
	SessionBadge        string   `json:"session_badge"`
	SpeedProfile        string   `json:"speed_profile"`
}
