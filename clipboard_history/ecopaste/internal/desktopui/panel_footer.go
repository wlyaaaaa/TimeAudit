package desktopui

import (
	"github.com/ayangweb/EcoPaste/internal/i18n"
	"github.com/nsgo-dev/nsgo/core"
	"github.com/nsgo-dev/nsgo/ui"
)

func panelFooter(cx *core.Scope, state *panelState) core.Node {
	count := core.Dynamic(func(cx *core.Scope) core.Node {
		i18n.Watch(cx)
		c := ui.ColorsOf(cx)
		return core.Text{
			ContentFunc: func() string {
				if state.isLocked() {
					return "已锁定"
				}
				if state.loading.Get() {
					return i18n.T(i18n.PanelLoading)
				}
				return labelCount(state.total.Get())
			},
			MaxLines: 1,
			Style:    core.Style{FontSize: 11, FlexShrink: core.NoShrink},
			StyleFunc: func() core.Style {
				if state.loading.Get() || state.isLocked() {
					return core.Style{Color: panelTertiaryInk(c.Now(), cx.Dark())}
				}
				return core.Style{Color: panelSecondaryInk(c.Now(), cx.Dark())}
			},
		}
	})
	rightChildren := make([]core.Node, 0, 2)
	if actions := panelTransferActions(cx, state); actions != nil {
		rightChildren = append(rightChildren, actions)
	}
	rightChildren = append(rightChildren, panelShortcutHelp(cx, state))
	right := core.View{
		Style: core.Style{
			Direction: core.Row, AlignItems: core.AlignCenter, JustifyContent: core.JustifyEnd,
			FlexGrow: 1, MinWidth: core.Pt(0), Gap: 6,
		},
		Children: rightChildren,
	}
	return core.View{
		Style: core.Style{
			Direction: core.Row, AlignItems: core.AlignCenter,
			Height: core.Pt(30), Padding: core.Symmetric(0, 12), Gap: 6,
			FlexShrink: core.NoShrink,
		},
		TestID:   "history-footer",
		Children: []core.Node{count, right},
	}
}
