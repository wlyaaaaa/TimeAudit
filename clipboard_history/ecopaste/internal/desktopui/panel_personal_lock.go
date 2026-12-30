package desktopui

import (
	"log/slog"

	"github.com/ayangweb/EcoPaste/internal/presentation"
	kubai "github.com/nsgo-dev/nsgo-icons-kubai"
	"github.com/nsgo-dev/nsgo/base"
	"github.com/nsgo-dev/nsgo/core"
	"github.com/nsgo-dev/nsgo/ui"
)

const (
	ownerAccentLightHex   = 0x00A650
	ownerAccentHoverHex   = 0x009246
	ownerAccentPressedHex = 0x007E3C
	ownerAccentDarkHex    = 0x16B863
)

func ownerAccentColor(dark bool) core.Color {
	if dark {
		return core.RGB(ownerAccentDarkHex)
	}
	return core.RGB(ownerAccentLightHex)
}

func (s *historyState) isLocked() bool {
	return s != nil && s.locked != nil && s.locked.Get()
}

// syncPersonalLock refreshes the locked signal from the host's live lease.
// Whenever personal data is locked or expires, every visible row, preview,
// group list, and pending query is cleared immediately so no stale private
// clipboard content can remain on screen.
func (s *historyState) syncPersonalLock() bool {
	if s == nil || s.personalLock == nil {
		return false
	}
	unlocked := s.personalLock.Unlocked()
	wasLocked := s.locked.Get()
	if !unlocked {
		s.locked.Set(true)
		s.clearLockedState()
		return true
	}
	if wasLocked {
		s.locked.Set(false)
		s.reload()
		s.reloadGroups()
		s.returnFocus()
	}
	return false
}

func (s *historyState) clearLockedState() {
	s.cancelRequests()
	s.groupsSeq.Add(1)
	s.pendingSelectID = ""
	s.items.Set(nil)
	s.rows.Set(nil)
	s.rowIndex = nil
	s.total.Set(0)
	s.hasMore.Set(false)
	s.failure.Set("")
	s.groups.Set(nil)
	s.setQueryValue("")
	s.clearSelection()
	s.resetPreview()
	s.deleteOpen.Set(false)
	s.pendingID.Set("")
	s.clearOpen.Set(false)
	s.groupPromptOpen.Set(false)
	s.groupPromptName.Set("")
	s.groupPromptRenameID.Set("")
	s.groupDeleteOpen.Set(false)
	s.groupDeleteID.Set("")
	if s.clearOverlays != nil {
		s.clearOverlays()
	}
	s.preview.Set(presentation.HistoryPreview{})
}

func (s *panelState) requestPersonalUnlock() {
	if s == nil || s.model.PersonalLock == nil || s.unlocking.Get() {
		return
	}
	if !s.syncPersonalLock() {
		return
	}
	s.unlocking.Set(true)
	ctx := s.ctx
	go func() {
		err := s.model.PersonalLock.Unlock(ctx)
		s.scope.Post(func() {
			if ctx.Err() != nil {
				return
			}
			s.unlocking.Set(false)
			if !s.syncPersonalLock() {
				s.notices.dismiss(panelNoticeID)
				return
			}
			if err != nil {
				slog.Warn("personal data unlock did not complete", "module", "desktopui.lock", "error", err)
			}
		})
	}()
}

func panelLockedOverlay(cx *core.Scope, state *panelState) core.Node {
	return core.Show{
		When: func() bool { return state.isLocked() },
		Then: func(cx *core.Scope) core.Node {
			colors := ui.ColorsOf(cx)
			return core.View{
				TestID: "panel-locked-overlay",
				Style: core.Style{
					Position: core.Absolute, Top: core.Pt(0), Right: core.Pt(0), Bottom: core.Pt(0), Left: core.Pt(0),
					AlignItems: core.AlignCenter, JustifyContent: core.JustifyCenter,
					Padding: core.Symmetric(24, 32), Gap: 8,
				},
				Children: []core.Node{
					core.View{
						TestID: "panel-locked-icon",
						Style: core.Style{
							Width: core.Pt(panelEmptyIconSize), Height: core.Pt(panelEmptyIconSize),
							AlignItems: core.AlignCenter, JustifyContent: core.JustifyCenter,
						},
						Children: []core.Node{kubai.Icon{Symbol: kubai.Lock(), Size: panelEmptyIconSize}},
					},
					core.Text{
						Content: "个人资料已锁定",
						Style: core.Style{
							FontSize: 14, LineHeight: 19, FontWeight: ui.Medium, TextAlign: core.TextAlignCenter,
						},
						StyleFunc: func() core.Style {
							return core.Style{Color: panelLabelInk(colors.Now(), cx.Dark())}
						},
					},
					core.Text{
						Content:  "解锁后可查看剪贴板历史并使用跨端传输",
						MaxLines: 2,
						Style: core.Style{
							FontSize: 11.5, LineHeight: 16, TextAlign: core.TextAlignCenter,
						},
						StyleFunc: func() core.Style {
							return core.Style{Color: panelSecondaryInk(colors.Now(), cx.Dark())}
						},
					},
					base.Button{
						TestID: "panel-unlock-personal",
						LabelFunc: func() string {
							if state.unlocking.Get() {
								return "正在验证…"
							}
							return "解锁个人资料"
						},
						Disabled: func() bool { return state.unlocking.Get() },
						OnPress:  func(core.PressEvent) { state.requestPersonalUnlock() },
						Style: core.Style{
							Height:         core.Pt(32),
							Padding:        core.Symmetric(0, 18),
							Margin:         core.Edges{Top: 6},
							CornerRadius:   8,
							BorderCurve:    core.BorderCurveContinuous,
							AlignItems:     core.AlignCenter,
							JustifyContent: core.JustifyCenter,
							Background:     core.RGB(ownerAccentLightHex),
							Hover:          &core.Style{Background: core.RGB(ownerAccentHoverHex)},
							Pressed:        &core.Style{Background: core.RGB(ownerAccentPressedHex)},
							Disabled:       &core.Style{Opacity: core.Alpha(0.55)},
						},
						Children: []core.Node{
							core.Text{
								ContentFunc: func() string {
									if state.unlocking.Get() {
										return "正在验证…"
									}
									return "解锁个人资料"
								},
								MaxLines: 1,
								Style: core.Style{
									FontSize:   12.5,
									FontWeight: ui.Medium,
									Color:      core.RGB(0xFFFFFF),
								},
							},
						},
					},
				},
			}
		},
	}
}
