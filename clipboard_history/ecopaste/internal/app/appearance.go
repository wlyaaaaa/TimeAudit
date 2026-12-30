package app

import (
	"github.com/ayangweb/EcoPaste/internal/settings"
	"github.com/nsgo-dev/nsgo/core"
)

// applyAppearance maps the stored theme to the appearance NSGo forces on
// every app window. "auto" follows the system; unset or unknown values default
// to light.
func applyAppearance(app *core.Scope, theme settings.Theme) {
	switch theme {
	case settings.ThemeDark:
		app.SetAppearance(core.AppearanceDark)
	case settings.ThemeAuto:
		app.SetAppearance(core.AppearanceSystem)
	default:
		app.SetAppearance(core.AppearanceLight)
	}
}
