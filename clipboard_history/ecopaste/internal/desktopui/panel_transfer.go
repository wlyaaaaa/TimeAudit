package desktopui

import (
	"log/slog"
	"strings"

	"github.com/nsgo-dev/nsgo/base"
	"github.com/nsgo-dev/nsgo/core"
	"github.com/nsgo-dev/nsgo/ui"
)

const transferNoticeID = "panel-transfer"

func (s *panelState) runTransfer(target, itemID string) {
	if s == nil || s.model.Transfer == nil || s.model.ReadOnly {
		return
	}
	if s.syncPersonalLock() {
		return
	}
	if s.transferBusy.Get() {
		s.notices.notify(transferNoticeID, noticeInfo, "正在传输中，请稍候", "")
		return
	}
	if target != "fetch" {
		if strings.TrimSpace(itemID) == "" {
			itemID = s.selectedID.Get()
		}
		if strings.TrimSpace(itemID) == "" {
			s.notices.notify(transferNoticeID, noticeInfo, "请先选中一条记录", "")
			return
		}
	}

	loadingText := "正在获取手机最新图片…"
	switch target {
	case "laptop":
		loadingText = "正在发给笔记本…"
	case "phone":
		loadingText = "正在发给手机…"
	}
	s.transferBusy.Set(true)
	s.notices.notify(transferNoticeID, noticeLoading, loadingText, "")

	ctx := s.ctx
	transfer := s.model.Transfer
	go func() {
		var (
			result TransferResult
			err    error
		)
		switch target {
		case "laptop":
			result, err = transfer.SendToLaptop(ctx, itemID)
		case "phone":
			result, err = transfer.SendToPhone(ctx, itemID)
		case "fetch":
			result, err = transfer.FetchPhoneImage(ctx)
		}
		s.scope.Post(func() {
			if ctx.Err() != nil {
				return
			}
			s.transferBusy.Set(false)
			if s.syncPersonalLock() {
				s.notices.dismiss(transferNoticeID)
				return
			}
			if err != nil {
				slog.Warn("cross-device clipboard transfer failed", "module", "desktopui.transfer", "target", target, "error", err)
				s.notices.failure(transferNoticeID, err.Error())
				return
			}
			msg := strings.TrimSpace(result.Message)
			if msg == "" {
				msg = "操作已完成"
			}
			if result.ItemID == "" && isTransferWarningMessage(msg) {
				s.notices.notify(transferNoticeID, noticeWarning, msg, "")
			} else {
				s.notices.success(transferNoticeID, msg)
			}
			if result.ItemID != "" {
				s.pendingSelectID = result.ItemID
				s.reload()
			}
		})
	}()
}

func isTransferWarningMessage(msg string) bool {
	for _, token := range []string{"未连接", "超时", "失败", "不支持", "没有找到", "为空", "未确认"} {
		if strings.Contains(msg, token) {
			return true
		}
	}
	return false
}

type footerActionSpec struct {
	label    string
	testID   string
	disabled func() bool
	onPress  func()
}

func footerActionButton(cx *core.Scope, spec footerActionSpec) core.Node {
	colors := ui.ColorsOf(cx)
	btnStyle := ui.Themed(cx, func() core.Style {
		p := colors.Now()
		dark := cx.Dark()
		accent := ownerAccentColor(dark)
		white := core.RGB(0xFFFFFF)
		rest := ui.Alpha(white, 0.36)
		border := ui.Alpha(p.Text, 0.10)
		if dark {
			rest = ui.Alpha(white, 0.08)
			border = ui.Alpha(white, 0.12)
		}
		return core.Style{
			Background:  rest,
			BorderColor: border,
			Hover: &core.Style{
				Background:  ui.Alpha(accent, 0.12),
				BorderColor: ui.Alpha(accent, 0.32),
			},
			Pressed: &core.Style{
				Background:  ui.Alpha(accent, 0.20),
				BorderColor: ui.Alpha(accent, 0.45),
			},
		}
	})
	return base.Button{
		Label:    spec.label,
		TestID:   spec.testID,
		Disabled: spec.disabled,
		OnPress: func(core.PressEvent) {
			if spec.onPress != nil {
				spec.onPress()
			}
		},
		Style: core.Style{
			Height:         core.Pt(22),
			Padding:        core.Symmetric(0, 7),
			CornerRadius:   6,
			BorderCurve:    core.BorderCurveContinuous,
			BorderWidth:    1,
			Direction:      core.Row,
			AlignItems:     core.AlignCenter,
			JustifyContent: core.JustifyCenter,
			FlexShrink:     core.NoShrink,
			Disabled:       &core.Style{Opacity: core.Alpha(0.38)},
		},
		StyleFunc: btnStyle,
		Children: []core.Node{
			core.Text{
				Content:  spec.label,
				MaxLines: 1,
				Style:    core.Style{FontSize: 11, FontWeight: ui.Medium},
				StyleFunc: func() core.Style {
					return core.Style{Color: panelLabelInk(colors.Now(), cx.Dark())}
				},
			},
		},
	}
}

func panelTransferActions(cx *core.Scope, state *panelState) core.Node {
	if state.model.Transfer == nil || state.model.ReadOnly {
		return nil
	}
	sendDisabled := func() bool {
		return state.isLocked() || state.transferBusy.Get() || state.selectedID.Get() == ""
	}
	fetchDisabled := func() bool {
		return state.isLocked() || state.transferBusy.Get()
	}
	return core.View{
		TestID: "panel-transfer-actions",
		Style: core.Style{
			Direction:  core.Row,
			AlignItems: core.AlignCenter,
			Gap:        4,
			FlexShrink: core.NoShrink,
		},
		Children: []core.Node{
			footerActionButton(cx, footerActionSpec{
				label:    "发给笔记本",
				testID:   "transfer-send-laptop",
				disabled: sendDisabled,
				onPress:  func() { state.runTransfer("laptop", "") },
			}),
			footerActionButton(cx, footerActionSpec{
				label:    "发给手机",
				testID:   "transfer-send-phone",
				disabled: sendDisabled,
				onPress:  func() { state.runTransfer("phone", "") },
			}),
			footerActionButton(cx, footerActionSpec{
				label:    "取手机新图",
				testID:   "transfer-fetch-phone",
				disabled: fetchDisabled,
				onPress:  func() { state.runTransfer("fetch", "") },
			}),
		},
	}
}
