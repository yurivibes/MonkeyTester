"""The viewer's shared look: colour themes, the CSS and the JS every page gets.

serve_page (app.py) replaces the `{{CSS}}`, `{{SETTINGS_CSS}}` and `{{JS}}`
placeholders in the HTML pages with SHARED_CSS + THEMES_CSS, SETTINGS_CSS and
SHARED_JS. THEMES is the registry behind GET/POST /api/theme (theme_info).
Pure data, no I/O: the saved theme is read by app.saved_theme().
Stdlib only.
"""


# ─── Colour themes (Settings → Configuration → Appearance) ───
# "dark" and "light" are the MonkeyTester palettes in SHARED_CSS. The others
# are common editor themes mapped onto the same tokens: each keeps its own
# accent and status colours, but any colour that missed WCAG 4.5:1 on the
# theme's backgrounds had only its lightness moved until it passed, and every
# accent stays clearly apart from PASS/FAIL (ThemeRegistryTests). "pair" is
# the opposite-mode theme of the same family (the login page's toggle).
THEMES = {
    "dark": {"label": "MonkeyTester Dark", "mode": "dark", "pair": "light"},
    "light": {"label": "MonkeyTester Light", "mode": "light", "pair": "dark"},
    "catppuccin-latte": {"label": "Catppuccin Latte", "mode": "light", "pair": "catppuccin-mocha", "vars": {
        "--bg": "#eff1f5", "--surface": "#e6e9ef", "--card": "#dce0e8", "--card-hover": "#ccd0da",
        "--text": "#4c4f69", "--text-muted": "#5e6175", "--accent": "#7f31e1", "--accent-dim": "#d5c3f3",
        "--acid": "#8839ef", "--on-acid": "#eff1f5", "--border": "#bcc0cc", "--border-strong": "#4c4f69",
        "--shadow": "#4c4f69", "--grid": "rgba(76,79,105,0.045)", "--pass": "#1e7105", "--fail": "#c50032",
        "--running": "#1357dd", "--warn": "#8f5300", "--pass-bg": "rgba(30,113,5,0.12)", "--fail-bg": "rgba(197,0,50,0.1)",
        "--skip": "#5e6175", "--skip-bg": "rgba(94,97,117,0.15)", "--on-status": "#ffffff", "--pop": "#8839ef",
        "--brand-2": "#c50032",
    }},
    "catppuccin-frappe": {"label": "Catppuccin Frappé", "mode": "dark", "pair": "catppuccin-latte", "vars": {
        "--bg": "#303446", "--surface": "#292c3c", "--card": "#414559", "--card-hover": "#51576d",
        "--text": "#c6d0f5", "--text-muted": "#adb5d5", "--accent": "#d0a5ec", "--accent-dim": "#524b69",
        "--acid": "#ca9ee6", "--on-acid": "#303446", "--border": "#51576d", "--border-strong": "#c6d0f5",
        "--shadow": "#c6d0f5", "--grid": "rgba(198,208,245,0.035)", "--pass": "#a6d189", "--fail": "#fb9b9c",
        "--running": "#98b5f8", "--warn": "#e5c890", "--pass-bg": "rgba(166,209,137,0.15)", "--fail-bg": "rgba(251,155,156,0.15)",
        "--skip": "#adb5d5", "--skip-bg": "rgba(173,181,213,0.15)", "--on-status": "#303446", "--pop": "#ca9ee6",
        "--brand-2": "#fb9b9c",
    }},
    "catppuccin-macchiato": {"label": "Catppuccin Macchiato", "mode": "dark", "pair": "catppuccin-latte", "vars": {
        "--bg": "#24273a", "--surface": "#1e2030", "--card": "#363a4f", "--card-hover": "#494d64",
        "--text": "#cad3f5", "--text-muted": "#a5adcb", "--accent": "#c6a0f6", "--accent-dim": "#484263",
        "--acid": "#c6a0f6", "--on-acid": "#24273a", "--border": "#494d64", "--border-strong": "#cad3f5",
        "--shadow": "#cad3f5", "--grid": "rgba(202,211,245,0.035)", "--pass": "#a6da95", "--fail": "#ee8998",
        "--running": "#8aadf4", "--warn": "#eed49f", "--pass-bg": "rgba(166,218,149,0.15)", "--fail-bg": "rgba(238,137,152,0.15)",
        "--skip": "#a5adcb", "--skip-bg": "rgba(165,173,203,0.15)", "--on-status": "#24273a", "--pop": "#c6a0f6",
        "--brand-2": "#ee8998",
    }},
    "catppuccin-mocha": {"label": "Catppuccin Mocha", "mode": "dark", "pair": "catppuccin-latte", "vars": {
        "--bg": "#1e1e2e", "--surface": "#181825", "--card": "#313244", "--card-hover": "#45475a",
        "--text": "#cdd6f4", "--text-muted": "#a6adc8", "--accent": "#cba6f7", "--accent-dim": "#443c5a",
        "--acid": "#cba6f7", "--on-acid": "#1e1e2e", "--border": "#45475a", "--border-strong": "#cdd6f4",
        "--shadow": "#cdd6f4", "--grid": "rgba(205,214,244,0.035)", "--pass": "#a6e3a1", "--fail": "#f38ba8",
        "--running": "#89b4fa", "--warn": "#f9e2af", "--pass-bg": "rgba(166,227,161,0.15)", "--fail-bg": "rgba(243,139,168,0.15)",
        "--skip": "#a6adc8", "--skip-bg": "rgba(166,173,200,0.15)", "--on-status": "#1e1e2e", "--pop": "#cba6f7",
        "--brand-2": "#f38ba8",
    }},
    "dracula": {"label": "Dracula", "mode": "dark", "pair": "light", "vars": {
        "--bg": "#282a36", "--surface": "#21222c", "--card": "#343746", "--card-hover": "#44475a",
        "--text": "#f8f8f2", "--text-muted": "#a3acd0", "--accent": "#bd93f9", "--accent-dim": "#494161",
        "--acid": "#bd93f9", "--on-acid": "#282a36", "--border": "#44475a", "--border-strong": "#f8f8f2",
        "--shadow": "#f8f8f2", "--grid": "rgba(248,248,242,0.035)", "--pass": "#50fa7b", "--fail": "#ff7a75",
        "--running": "#8be9fd", "--warn": "#f1fa8c", "--pass-bg": "rgba(80,250,123,0.15)", "--fail-bg": "rgba(255,122,117,0.15)",
        "--skip": "#a3acd0", "--skip-bg": "rgba(163,172,208,0.15)", "--on-status": "#282a36", "--pop": "#bd93f9",
        "--brand-2": "#ff7a75",
    }},
    "nord": {"label": "Nord", "mode": "dark", "pair": "light", "vars": {
        "--bg": "#2e3440", "--surface": "#3b4252", "--card": "#3b4252", "--card-hover": "#434c5e",
        "--text": "#eceff4", "--text-muted": "#d8dee9", "--accent": "#95b4d2", "--accent-dim": "#404c5c",
        "--acid": "#81a1c1", "--on-acid": "#2e3440", "--border": "#4c566a", "--border-strong": "#eceff4",
        "--shadow": "#eceff4", "--grid": "rgba(236,239,244,0.035)", "--pass": "#a3be8c", "--fail": "#ee999f",
        "--running": "#c9a5c2", "--warn": "#ebcb8b", "--pass-bg": "rgba(163,190,140,0.15)", "--fail-bg": "rgba(238,153,159,0.15)",
        "--skip": "#d8dee9", "--skip-bg": "rgba(216,222,233,0.15)", "--on-status": "#2e3440", "--pop": "#81a1c1",
        "--brand-2": "#ee999f",
    }},
    "gruvbox-dark": {"label": "Gruvbox Dark", "mode": "dark", "pair": "gruvbox-light", "vars": {
        "--bg": "#282828", "--surface": "#1d2021", "--card": "#3c3836", "--card-hover": "#504945",
        "--text": "#ebdbb2", "--text-muted": "#b1a28e", "--accent": "#8aab9e", "--accent-dim": "#3c4441",
        "--acid": "#83a598", "--on-acid": "#282828", "--border": "#504945", "--border-strong": "#ebdbb2",
        "--shadow": "#ebdbb2", "--grid": "rgba(235,219,178,0.035)", "--pass": "#b8bb26", "--fail": "#ff7d66",
        "--running": "#da8ea3", "--warn": "#fabd2f", "--pass-bg": "rgba(184,187,38,0.15)", "--fail-bg": "rgba(255,125,102,0.15)",
        "--skip": "#b1a28e", "--skip-bg": "rgba(177,162,142,0.15)", "--on-status": "#282828", "--pop": "#83a598",
        "--brand-2": "#ff7d66",
    }},
    "gruvbox-light": {"label": "Gruvbox Light", "mode": "light", "pair": "gruvbox-dark", "vars": {
        "--bg": "#fbf1c7", "--surface": "#f9f5d7", "--card": "#ebdbb2", "--card-hover": "#d5c4a1",
        "--text": "#3c3836", "--text-muted": "#685d53", "--accent": "#076678", "--accent-dim": "#beceb3",
        "--acid": "#076678", "--on-acid": "#fbf1c7", "--border": "#d5c4a1", "--border-strong": "#3c3836",
        "--shadow": "#3c3836", "--grid": "rgba(60,56,54,0.045)", "--pass": "#676200", "--fail": "#9d0006",
        "--running": "#8f3f71", "--warn": "#885400", "--pass-bg": "rgba(103,98,0,0.12)", "--fail-bg": "rgba(157,0,6,0.1)",
        "--skip": "#685d53", "--skip-bg": "rgba(104,93,83,0.15)", "--on-status": "#ffffff", "--pop": "#076678",
        "--brand-2": "#9d0006",
    }},
    "solarized-dark": {"label": "Solarized Dark", "mode": "dark", "pair": "solarized-light", "vars": {
        "--bg": "#002b36", "--surface": "#00212b", "--card": "#073642", "--card-hover": "#0a4252",
        "--text": "#93a1a1", "--text-muted": "#8c9d9f", "--accent": "#8d94e1", "--accent-dim": "#183a55",
        "--acid": "#6c71c4", "--on-acid": "#000000", "--border": "#0a4252", "--border-strong": "#93a1a1",
        "--shadow": "#93a1a1", "--grid": "rgba(147,161,161,0.035)", "--pass": "#90a426", "--fail": "#fe6a5e",
        "--running": "#4aa1e4", "--warn": "#bf9427", "--pass-bg": "rgba(144,164,38,0.15)", "--fail-bg": "rgba(254,106,94,0.15)",
        "--skip": "#8c9d9f", "--skip-bg": "rgba(140,157,159,0.15)", "--on-status": "#002b36", "--pop": "#6c71c4",
        "--brand-2": "#fe6a5e",
    }},
    "solarized-light": {"label": "Solarized Light", "mode": "light", "pair": "solarized-dark", "vars": {
        "--bg": "#fdf6e3", "--surface": "#fffbf0", "--card": "#eee8d5", "--card-hover": "#e4ddc8",
        "--text": "#546a70", "--text-muted": "#556971", "--accent": "#5c60ac", "--accent-dim": "#d9d5db",
        "--acid": "#6c71c4", "--on-acid": "#000000", "--border": "#d6cfb8", "--border-strong": "#546a70",
        "--shadow": "#546a70", "--grid": "rgba(84,106,112,0.045)", "--pass": "#5e6e00", "--fail": "#c62524",
        "--running": "#086ba8", "--warn": "#856100", "--pass-bg": "rgba(94,110,0,0.12)", "--fail-bg": "rgba(198,37,36,0.1)",
        "--skip": "#556971", "--skip-bg": "rgba(85,105,113,0.15)", "--on-status": "#ffffff", "--pop": "#6c71c4",
        "--brand-2": "#c62524",
    }},
    "tokyo-night": {"label": "Tokyo Night", "mode": "dark", "pair": "light", "vars": {
        "--bg": "#1a1b26", "--surface": "#16161e", "--card": "#24283b", "--card-hover": "#292e42",
        "--text": "#c0caf5", "--text-muted": "#a9b1d6", "--accent": "#bb9af7", "--accent-dim": "#3d3754",
        "--acid": "#bb9af7", "--on-acid": "#1a1b26", "--border": "#3b4261", "--border-strong": "#c0caf5",
        "--shadow": "#c0caf5", "--grid": "rgba(192,202,245,0.035)", "--pass": "#9ece6a", "--fail": "#f7768e",
        "--running": "#7aa2f7", "--warn": "#e0af68", "--pass-bg": "rgba(158,206,106,0.15)", "--fail-bg": "rgba(247,118,142,0.15)",
        "--skip": "#a9b1d6", "--skip-bg": "rgba(169,177,214,0.15)", "--on-status": "#1a1b26", "--pop": "#bb9af7",
        "--brand-2": "#f7768e",
    }},
    "one-dark": {"label": "One Dark", "mode": "dark", "pair": "light", "vars": {
        "--bg": "#282c34", "--surface": "#21252b", "--card": "#2c313c", "--card-hover": "#3b4048",
        "--text": "#abb2bf", "--text-muted": "#9da5b4", "--accent": "#c97ce0", "--accent-dim": "#4b3d59",
        "--acid": "#c678dd", "--on-acid": "#282c34", "--border": "#3e4451", "--border-strong": "#abb2bf",
        "--shadow": "#abb2bf", "--grid": "rgba(171,178,191,0.035)", "--pass": "#98c379", "--fail": "#ea7981",
        "--running": "#61afef", "--warn": "#e5c07b", "--pass-bg": "rgba(152,195,121,0.15)", "--fail-bg": "rgba(234,121,129,0.15)",
        "--skip": "#9da5b4", "--skip-bg": "rgba(157,165,180,0.15)", "--on-status": "#282c34", "--pop": "#c678dd",
        "--brand-2": "#ea7981",
    }},
    "github-dark": {"label": "GitHub Dark", "mode": "dark", "pair": "github-light", "vars": {
        "--bg": "#0d1117", "--surface": "#010409", "--card": "#161b22", "--card-hover": "#1c2128",
        "--text": "#e6edf3", "--text-muted": "#8d96a0", "--accent": "#58a6ff", "--accent-dim": "#1e324a",
        "--acid": "#58a6ff", "--on-acid": "#0d1117", "--border": "#30363d", "--border-strong": "#e6edf3",
        "--shadow": "#e6edf3", "--grid": "rgba(230,237,243,0.035)", "--pass": "#3fb950", "--fail": "#f85149",
        "--running": "#a371f7", "--warn": "#d29922", "--pass-bg": "rgba(63,185,80,0.15)", "--fail-bg": "rgba(248,81,73,0.15)",
        "--skip": "#8d96a0", "--skip-bg": "rgba(141,150,160,0.15)", "--on-status": "#0d1117", "--pop": "#58a6ff",
        "--brand-2": "#f85149",
    }},
    "github-light": {"label": "GitHub Light", "mode": "light", "pair": "github-dark", "vars": {
        "--bg": "#ffffff", "--surface": "#f6f8fa", "--card": "#f6f8fa", "--card-hover": "#eaeef2",
        "--text": "#1f2328", "--text-muted": "#59636e", "--accent": "#0969da", "--accent-dim": "#c2daf6",
        "--acid": "#0969da", "--on-acid": "#ffffff", "--border": "#d0d7de", "--border-strong": "#1f2328",
        "--shadow": "#1f2328", "--grid": "rgba(31,35,40,0.045)", "--pass": "#1a7f37", "--fail": "#d1242f",
        "--running": "#8250df", "--warn": "#986600", "--pass-bg": "rgba(26,127,55,0.12)", "--fail-bg": "rgba(209,36,47,0.1)",
        "--skip": "#59636e", "--skip-bg": "rgba(89,99,110,0.15)", "--on-status": "#ffffff", "--pop": "#0969da",
        "--brand-2": "#d1242f",
    }},
}


def theme_css():
    """One `:root[data-theme=<id>]` block per extra theme (not dark/light,
    which live in SHARED_CSS)."""
    out = []
    for key, theme in THEMES.items():
        if "vars" not in theme:
            continue
        body = "\n".join(f"    {name}: {value};" for name, value in theme["vars"].items())
        # color-scheme themes the native parts (dropdown lists, scrollbars).
        out.append(f'/* {theme["label"]} */\n:root[data-theme="{key}"] {{\n'
                   f'    color-scheme: {theme["mode"]};\n{body}\n}}')
    return "\n".join(out) + "\n"


THEMES_CSS = theme_css()


def theme_info(theme):
    """GET/POST /api/theme answer: the theme plus its mode, pair and the list
    the Settings dropdown renders."""
    return {"theme": theme, "mode": THEMES[theme]["mode"], "pair": THEMES[theme]["pair"],
            "themes": [{"id": k, "label": v["label"], "mode": v["mode"]} for k, v in THEMES.items()]}


SHARED_CSS = r"""
/* Palette shared with the MonkeyTester website: ink, bone and orange.
   Dark is the default; light (Settings → Configuration) is the bone-paper version.
   --accent is the text-safe accent; --acid is the fill colour, with --on-acid
   as the text drawn on it. PASS keeps its own green so it never reads as
   "accent". */
:root {
    color-scheme: dark;
    --bg: #060606;
    --surface: #0e0e0e;
    --card: #161616;
    --card-hover: #1f1f1f;
    --accent: #ff6a00;
    --accent-dim: #2a1400;
    --acid: #ff6a00;
    --on-acid: #060606;
    --text: #efece4;
    --text-muted: #a5a298;
    --border: #2e2e2e;
    --border-strong: #efece4;
    --shadow: #efece4;
    --grid: rgba(239,236,228,0.035);
    --pass: #3fb950;
    --pass-bg: rgba(63,185,80,0.15);
    --fail: #ff1f4f;
    --fail-bg: rgba(255,31,79,0.15);
    --skip: #a5a298;
    --skip-bg: rgba(165,162,152,0.15);
    --running: #60a5fa;
    --warn: #ffd400;
    --on-status: #060606;
    --pop: #ff6a00;
    --brand-2: #ff1f4f;
}
/* Light theme (opt-in via Settings → Appearance → Theme) */
:root[data-theme="light"] {
    color-scheme: light;
    --bg: #efece4;
    --surface: #f7f5ef;
    --card: #e4e0d5;
    --card-hover: #d9d4c7;
    --accent: #9a3d00;
    --accent-dim: #ffd9bf;
    --acid: #ff6a00;
    --on-acid: #0b0b0b;
    --text: #0b0b0b;
    --text-muted: #5c5950;
    --border: #c9c4b6;
    --border-strong: #0b0b0b;
    --shadow: #0b0b0b;
    --grid: rgba(11,11,11,0.045);
    --pass: #136c2e;
    --pass-bg: rgba(19,108,46,0.12);
    --fail: #b3083a;
    --fail-bg: rgba(179,8,58,0.1);
    --skip: #5c5950;
    --skip-bg: rgba(92,89,80,0.15);
    --running: #1d5fd6;
    --warn: #7a5e00;
    --on-status: #ffffff;
    --pop: #ff6a00;
    --brand-2: #b3083a;
}
* { margin: 0; padding: 0; box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif; background: var(--bg); color: var(--text); }
.container { max-width: 1600px; margin: 0 auto; padding: 20px 24px; }
.site-header { padding: 16px 0; border-bottom: 1px solid var(--border); margin-bottom: 16px; display: flex; align-items: center; gap: 16px; flex-wrap: wrap; }
h1 { font-size: 1.3rem; font-weight: 600; background: linear-gradient(135deg, var(--accent), var(--brand-2)); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }
.site-brand { flex-shrink: 0; }
.site-brand a { color: inherit; text-decoration: none; }
:root { --nav-width: 220px; }
:root[data-nav-collapsed="true"] { --nav-width: 60px; }
body:has(#site-nav) { padding-left: var(--nav-width); }
.site-nav { position: fixed; inset: 0 auto 0 0; z-index: 100; width: var(--nav-width); display: flex; flex-direction: column; gap: 4px; padding: 12px 10px; background: var(--surface); border-right: 1px solid var(--border); }
.site-nav-spacer { flex: 1; }
.site-nav-link { display: flex; align-items: center; gap: 12px; width: 100%; min-height: 40px; padding: 8px 10px; background: none; border: 0; border-radius: 6px; color: var(--text-muted); font: inherit; font-size: 0.85rem; text-align: left; text-decoration: none; white-space: nowrap; cursor: pointer; transition: background 0.15s, color 0.15s; }
.site-nav-link:hover { background: var(--card); color: var(--text); }
.site-nav-link:focus-visible { outline: 2px solid var(--accent); outline-offset: -2px; }
.site-nav-link[aria-current="page"], .site-nav-link.has-current { background: var(--card); color: var(--accent); font-weight: 500; }
.site-nav-icon { width: 20px; height: 20px; flex-shrink: 0; fill: none; stroke: currentColor; stroke-width: 1.8; stroke-linecap: round; stroke-linejoin: round; }
.site-nav-label { overflow: hidden; text-overflow: ellipsis; }
:root[data-nav-collapsed="true"] .site-nav > * > .site-nav-label,
:root[data-nav-collapsed="true"] .site-nav-settings > a > .site-nav-label { display: none; }
.site-nav-settings { position: relative; }
/* Submenu: a flyout to the right of the sidebar on hover or keyboard focus. */
.site-nav-submenu { display: none; flex-direction: column; gap: 2px; position: absolute; left: calc(100% + 10px); bottom: 0; min-width: 190px; padding: 6px; background: var(--surface); border: 1px solid var(--border); border-radius: 8px; box-shadow: 0 6px 20px rgba(0,0,0,0.35); }
.site-nav-settings:hover .site-nav-submenu, .site-nav-settings:focus-within .site-nav-submenu { display: flex; }
/* Touch screens can't hover, so keep it open on its own pages to reach Device Config. */
@media (hover: none) { .site-nav-settings.in-section .site-nav-submenu { display: flex; } }
/* Invisible bridge so the pointer can cross the gap without closing the flyout. */
.site-nav-submenu::before { content: ''; position: absolute; top: 0; bottom: 0; left: -12px; width: 12px; }
/* Selecting an item collapses the flyout (data-submenu-dismissed is set by
   the nav JS on click and persists across pages until the pointer re-enters
   the Settings block or Settings itself is clicked again). */
:root[data-submenu-dismissed="true"] .site-nav-settings .site-nav-submenu { display: none; }
/* In-view back button (MT_NATIVE_BACK pages only): a floating arrow just
   right of the menu column, at the top-left of the page content itself.
   On the home page there is nothing to go back to, so it renders greyed
   out and disabled instead of being hidden. */
.mt-back-btn { position: fixed; top: 12px; left: calc(var(--nav-width) + 14px); z-index: 101; width: 36px; height: 36px; border-radius: 50%; display: flex; align-items: center; justify-content: center; background: var(--surface); border: 1px solid var(--border); box-shadow: 0 4px 12px rgba(0,0,0,0.3); color: var(--text-muted); cursor: pointer; transition: background 0.15s, color 0.15s; }
.mt-back-btn:hover { background: var(--card); color: var(--text); }
.mt-back-btn:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.mt-back-btn svg { width: 20px; height: 20px; fill: none; stroke: currentColor; stroke-width: 1.8; stroke-linecap: round; stroke-linejoin: round; }
.mt-back-btn[disabled] { opacity: 0.45; cursor: default; box-shadow: none; }
.mt-back-btn[disabled]:hover { background: var(--surface); color: var(--text-muted); }
body:has(#mt-back-btn) .site-brand { margin-left: 50px; }
.header-actions { margin-left: auto; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.page-title { margin-bottom: 16px; font-size: 1.1rem; font-weight: 600; }
.breadcrumb { font-size: 0.85rem; margin: 0 0 16px; }
.breadcrumb span { cursor: pointer; color: var(--accent); }
.breadcrumb span:hover { text-decoration: underline; }
.breadcrumb .sep { color: var(--text-muted); margin: 0 6px; }
@media (max-width: 700px) {
    /* Small screens always get the icon rail, so content keeps its width. */
    :root { --nav-width: 60px; }
    .site-nav > * > .site-nav-label, .site-nav-settings > a > .site-nav-label { display: none; }
    #site-nav-toggle { display: none; }
    .header-actions { margin-left: 0; }
}

/* Run list (index.html) */
.run-list { display: flex; flex-direction: column; gap: 6px; }
.run-item { background: var(--surface); padding: 12px 16px; border-radius: 8px; cursor: pointer; display: flex; justify-content: space-between; align-items: center; border: 1px solid var(--border); transition: border-color 0.15s; }
.run-item:hover { border-color: var(--accent); }
.run-info { display: flex; flex-direction: column; gap: 2px; }
.run-id { font-weight: 600; font-size: 0.95rem; }
.run-date { font-size: 0.75rem; color: var(--text-muted); white-space: nowrap; }
.run-sub { display: flex; align-items: center; gap: 8px; }
.run-branch { font-size: 0.75rem; color: var(--accent); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; white-space: nowrap; }
.run-badge { flex-shrink: 0; }

/* Metadata & stats */
.run-meta-bar { background: var(--surface); padding: 10px 16px; border-radius: 8px; margin-bottom: 12px; display: flex; gap: 20px; flex-wrap: wrap; border: 1px solid var(--border); align-items: center; }
.run-meta-item { font-size: 0.8rem; color: var(--text-muted); }
.run-meta-item b { color: var(--accent); }

/* Shared secondary button (header actions, logs, etc.) */
.btn-secondary { background: var(--surface); border: 1px solid var(--border); color: var(--text); padding: 4px 8px; border-radius: 4px; font-size: 0.8rem; cursor: pointer; }
.btn-secondary:hover { background: var(--card); }

.stats-bar { display: flex; gap: 10px; margin-bottom: 14px; flex-wrap: wrap; }
.stat-item { background: var(--surface); padding: 6px 14px; border-radius: 6px; font-size: 0.85rem; border: 1px solid var(--border); }
.stat-item .count { font-weight: 700; }
.stat-item.pass .count { color: var(--pass); }
.stat-item.fail .count { color: var(--fail); }
.stat-item.total .count { color: var(--accent); }

/* Test panel layout */
.tests-panel { min-width: 0; }
.run-summary { grid-column: 1 / -1; }

/* Logs page */
.logs-full { margin-top: 8px; }
.logs-content {
    background: var(--surface); color: var(--text); font-family: var(--mono);
    font-size: 0.72rem; padding: 12px; border-radius: 8px;
    max-height: 80vh; overflow-y: auto; border: 1px solid var(--border);
    margin-top: 8px; width: 100%; white-space: pre-wrap; word-break: break-all;
}

.tests-main { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; min-height: 60vh; }

/* Video panel (inside tests-main, right column) */
.video-panel { align-self: start; position: sticky; top: 20px; }
.video-section { margin-top: 16px; display: block; }
.video-container { background: #000; border-radius: 10px; overflow: hidden; border: 1px solid var(--border); display: block; width: 100%; }
/* Standard 16:8 video box: every recording renders at one fixed height and
   width = 2 x height; the black background letterboxes sources of any aspect. */
.video-container video { width: 100%; aspect-ratio: 16 / 8; height: auto; display: block; background: #000; }

.test-body-layout { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
.test-content { min-width: 0; }

/* Test cases list */
.tests-list { display: flex; flex-direction: column; gap: 12px; }
.test-case { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; overflow: visible; }
.test-case-header { display: flex; justify-content: space-between; align-items: center; padding: 12px 16px; background: var(--card); border-bottom: 1px solid var(--border); }
.test-case-name { font-weight: 600; font-size: 0.95rem; }
.badge { display: inline-block; padding: 3px 10px; border-radius: 20px; font-size: 0.7rem; font-weight: 700; letter-spacing: 0.5px; }
.badge.pass { background: var(--pass-bg); color: var(--pass); border: 1px solid color-mix(in srgb, var(--pass) 30%, transparent); }
.badge.fail { background: var(--fail-bg); color: var(--fail); border: 1px solid color-mix(in srgb, var(--fail) 30%, transparent); }
.badge.skip { background: var(--skip-bg); color: var(--skip); border: 1px solid color-mix(in srgb, var(--skip) 30%, transparent); }
.badge.running {
    background: color-mix(in srgb, var(--running) 20%, transparent);
    color: var(--running);
    border: 1px solid color-mix(in srgb, var(--running) 50%, transparent);
    animation: pulse-running 1.5s ease-in-out infinite;
}
@keyframes pulse-running {
    0%, 100% { box-shadow: 0 0 0 0 color-mix(in srgb, var(--running) 30%, transparent); }
    50% { box-shadow: 0 0 0 4px color-mix(in srgb, var(--running) 10%, transparent); }
}
.badge.error { background: var(--fail-bg); color: var(--fail); border: 1px solid color-mix(in srgb, var(--fail) 30%, transparent); }
.badge.unknown { background: color-mix(in srgb, var(--skip) 15%, transparent); color: var(--text-muted); border: 1px solid var(--border); }
.badge.cancelled { background: color-mix(in srgb, var(--skip) 15%, transparent); color: var(--text-muted); border: 1px dashed var(--border); }
.badge.unavailable { background: color-mix(in srgb, var(--warn) 15%, transparent); color: var(--warn); border: 1px dashed color-mix(in srgb, var(--warn) 50%, transparent); }
.setup-log-btn { display: inline-block; margin-top: 8px; padding: 4px 10px; border: 1px solid var(--border); border-radius: 6px; color: var(--accent); text-decoration: none; font-size: 0.85em; }
.setup-log-btn:hover { background: color-mix(in srgb, var(--accent) 10%, transparent); }
.badge.recording { background: color-mix(in srgb, var(--warn) 15%, transparent); color: var(--warn); border: 1px solid color-mix(in srgb, var(--warn) 40%, transparent); }
.snapshot-recording { color: var(--warn); font-weight: 600; }
.snapshot-result { margin-top: 6px; padding: 6px 8px; border: 1px solid var(--border); border-radius: 6px; }
.snapshot-result.match { border-color: color-mix(in srgb, var(--pass) 40%, transparent); }
.snapshot-result.mismatch, .snapshot-result.missing, .snapshot-result.error { border-color: color-mix(in srgb, var(--fail) 50%, transparent); }
.snapshot-result.recorded { border-color: color-mix(in srgb, var(--warn) 50%, transparent); }
.snapshot-head { display: flex; gap: 8px; align-items: baseline; font-size: 0.8rem; }
.snapshot-status { font-weight: 600; }
.snapshot-result.match .snapshot-status { color: var(--pass); }
.snapshot-result.mismatch .snapshot-status, .snapshot-result.missing .snapshot-status, .snapshot-result.error .snapshot-status { color: var(--fail); }
.snapshot-result.recorded .snapshot-status { color: var(--warn); }
.snapshot-class { font-family: monospace; color: var(--text-muted); }
.snapshot-message { font-size: 0.75rem; color: var(--text-muted); margin-top: 2px; word-break: break-word; }
.snapshot-panes { display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; margin-top: 6px; }
.snapshot-pane { margin: 0; }
.snapshot-pane figcaption { font-size: 0.7rem; color: var(--text-muted); margin-bottom: 2px; }
.snapshot-pane img { width: 100%; border-radius: 4px; border: 1px solid var(--border); }
.snapshot-none { font-size: 0.7rem; color: var(--text-muted); padding: 12px 0; text-align: center; border: 1px dashed var(--border); border-radius: 4px; }
.step-layout { font-size: 0.75rem; margin-top: 2px; font-family: monospace; }
.step-layout.ok { color: var(--pass); }
.step-layout.bad { color: var(--fail); }

.test-case-body { padding: 14px 16px; }

/* Steps */
.steps-section { margin-bottom: 12px; }
.steps-section h3 { font-size: 0.75rem; font-weight: 600; color: var(--text-muted); text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 8px; }
.steps-list { display: flex; flex-direction: column; gap: 2px; }
.step-row { display: flex; align-items: flex-start; gap: 10px; padding: 6px 8px; border-radius: 4px; transition: background 0.1s; }
.step-row:hover { background: var(--card); }
.step-status { width: 8px; height: 8px; border-radius: 50%; margin-top: 5px; flex-shrink: 0; }
.step-status.pass { background: var(--pass); }
.step-status.fail { background: var(--fail); }
.step-status.skipped { background: var(--skip); }
.step-content { flex: 1; min-width: 0; }
.step-command { font-weight: 600; color: var(--accent); font-size: 0.8rem; }
.step-args { color: var(--text); font-size: 0.8rem; margin-top: 1px; }
.step-block { color: var(--text); font-size: 0.75rem; margin: 2px 0 0 0; padding: 4px 8px; background: var(--card); border-left: 2px solid var(--border); white-space: pre-wrap; word-break: break-word; }
.step-description { color: var(--text); font-size: 0.8rem; margin-top: 2px; }
.step-reason { color: var(--fail); font-style: italic; font-size: 0.75rem; margin-top: 2px; }

/* Test file view (Show test file) */
.source-details { margin-top: 12px; }
.source-details summary { cursor: pointer; color: var(--accent); font-size: 0.8rem; font-weight: 500; }
.source-label { margin-top: 8px; color: var(--text-muted); font-size: 0.72rem; font-weight: 600; }
.source-view { background: var(--bg); padding: 12px; border-radius: 6px; font-family: 'SF Mono', 'Fira Code', 'Consolas', monospace; font-size: 0.72rem; max-height: 300px; overflow: auto; margin-top: 4px; color: var(--text); border: 1px solid var(--border); line-height: 1.5; white-space: pre-wrap; }

/* Loading */
.loading { text-align: center; padding: 30px; color: var(--text-muted); font-size: 0.9rem; }

/* DL button */
.dl-btn { background: var(--surface); border: 1px solid var(--border); color: var(--text); padding: 5px 12px; border-radius: 6px; cursor: pointer; font-size: 0.75rem; margin-top: 8px; display: inline-flex; align-items: center; gap: 4px; text-decoration: none; transition: all 0.15s; }
.dl-btn:hover { border-color: var(--accent); color: var(--accent); }

/* Summary (logs.html) */
.summary { background: var(--surface); padding: 16px; border-radius: 8px; margin-bottom: 20px; white-space: pre-wrap; font-family: monospace; font-size: 0.82rem; word-break: break-word; border: 1px solid var(--border); }

/* Scrollbar */
::-webkit-scrollbar { width: 8px; height: 8px; }
::-webkit-scrollbar-track { background: var(--bg); }
::-webkit-scrollbar-thumb { background: var(--border); border-radius: 4px; }
::-webkit-scrollbar-thumb:hover { background: var(--text-muted); }



# ── Live stream page ──
.nav a { color: var(--text-muted); text-decoration: none; padding: 4px 12px; border-radius: 6px; font-size: 0.85rem; transition: all 0.15s; }
.nav a:hover, .nav a.active { color: var(--accent); background: var(--card); }

.stream-layout { display: grid; grid-template-columns: 280px 1fr; gap: 16px; }
.stream-controls { display: flex; flex-direction: column; gap: 12px; }
.stream-controls label { font-size: 0.8rem; font-weight: 600; color: var(--text-muted); text-transform: uppercase; letter-spacing: 0.5px; }
.stream-controls select { background: var(--surface); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 8px 12px; font-size: 0.9rem; width: 100%; cursor: pointer; }
.stream-controls select:focus { outline: none; border-color: var(--accent); }
.device-info { font-size: 0.75rem; color: var(--text-muted); padding: 8px 0; border-top: 1px solid var(--border); }
.stream-status { display: flex; align-items: center; gap: 8px; font-size: 0.85rem; padding: 8px 0; }
.status-dot { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; background: var(--text-muted); }
.status-dot.connected { background: var(--pass); box-shadow: 0 0 6px color-mix(in srgb, var(--pass) 40%, transparent); }
.status-dot.disconnected { background: var(--fail); }

.stream-viewport { display: flex; flex-direction: column; }
.stream-player { position: relative; background: #000; border-radius: 10px; overflow: hidden; border: 1px solid var(--border); width: 100%; aspect-ratio: 16 / 9; display: flex; align-items: center; justify-content: center; }
.stream-player video { width: 100%; height: auto; display: block; }
.stream-overlay { position: absolute; inset: 0; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 12px; background: rgba(0,0,0,0.7); color: var(--text-muted); font-size: 0.9rem; }
.overlay-spinner { width: 32px; height: 32px; border: 3px solid var(--border); border-top-color: var(--accent); border-radius: 50%; animation: spin 0.8s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
.stream-device-port { display: flex; flex-direction: column; gap: 4px; padding: 8px 0; border-top: 1px solid var(--border); }
.stream-device-port span { font-size: 0.8rem; color: var(--text); font-family: monospace; }
.stream-zoom-controls { margin-top: 10px; align-self: center; display: flex; align-items: center; gap: 8px; background: var(--surface); border: 1px solid var(--border); border-radius: 20px; padding: 4px 10px; }
.stream-zoom-controls button { background: var(--surface); border: 1px solid var(--border); color: var(--text); width: 24px; height: 24px; border-radius: 50%; cursor: pointer; font-size: 0.9rem; line-height: 1; display: flex; align-items: center; justify-content: center; padding: 0; }
.stream-zoom-controls button:hover:not(:disabled) { border-color: var(--accent); color: var(--accent); }
.stream-zoom-controls button:disabled { opacity: 0.4; cursor: default; }
.stream-zoom-controls span { font-size: 0.75rem; color: var(--text-muted); min-width: 36px; text-align: center; }

/* ── Brutalist layer: the MonkeyTester website's look ──
   Fonts are served by the viewer from fonts/ (no external requests).
   Corners are square everywhere; only spinners and the press-overlay
   markers stay round. Raised things get hard offset shadows, never blur:
   --pop is the orange accent in both themes. */
@font-face { font-family: "Anton"; src: url(/fonts/anton.woff2) format("woff2"); font-display: swap; }
@font-face { font-family: "Space Grotesk"; src: url(/fonts/space-grotesk.woff2) format("woff2"); font-weight: 300 700; font-display: swap; }
@font-face { font-family: "JetBrains Mono"; src: url(/fonts/jetbrains-mono.woff2) format("woff2"); font-weight: 100 800; font-display: swap; }
:root {
    --display: "Anton", Impact, "Arial Narrow", sans-serif;
    --sans: "Space Grotesk", system-ui, -apple-system, "Segoe UI", sans-serif;
    --mono: "JetBrains Mono", ui-monospace, Menlo, monospace;
}
body {
    font-family: var(--sans);
    background-image: linear-gradient(var(--grid) 1px, transparent 1px), linear-gradient(90deg, var(--grid) 1px, transparent 1px);
    background-size: 80px 80px;
}
::selection { background: var(--acid); color: var(--on-acid); }
*, *::before, *::after, ::-webkit-scrollbar-thumb { border-radius: 0 !important; }
.overlay-spinner, .live-stream-overlay .spinner, .press-tap, .press-tap::after,
.press-swipe::before, .press-swipe::after { border-radius: 50% !important; }
input, select, textarea, button { font-family: inherit; }
::-webkit-scrollbar-thumb { background: var(--text-muted); }
::-webkit-scrollbar-thumb:hover { background: var(--text); }
code, pre, kbd, samp, .logs-content, .source-view, .summary, .snapshot-class, .step-layout,
.run-branch, .stream-device-port span, .step-block, .step-command { font-family: var(--mono); }

/* Type */
h1.site-brand { display: flex; align-items: center; gap: 10px; font-family: var(--display); font-weight: 400; font-size: 1.55rem; letter-spacing: 0.04em; text-transform: uppercase; background: none; -webkit-text-fill-color: currentColor; color: var(--text); }
h1.site-brand::before { content: ""; width: 14px; height: 14px; flex-shrink: 0; background: var(--acid); box-shadow: 3px 3px 0 var(--shadow); }
.page-title, .settings-section h3 { font-family: var(--display); font-weight: 400; letter-spacing: 0.03em; text-transform: uppercase; }
.page-title { font-size: 1.7rem; }
.settings-section h3 { font-size: 1.25rem; }
.run-id, .test-case-name { font-weight: 700; }
.site-nav-link, .badge, .btn-secondary, .dl-btn, .setup-log-btn, .steps-section h3, .stream-controls label,
.settings-field label, .source-label, .snapshot-pane figcaption, .source-details summary {
    font-family: var(--mono); text-transform: uppercase; letter-spacing: 0.08em;
}
.site-nav-link { font-size: 0.72rem; }
.badge { font-size: 0.64rem; padding: 3px 8px; }
/* Status badges are solid blocks, not tints, so they read at a glance. */
.badge.pass { background: var(--pass); border-color: var(--pass); color: var(--on-status); }
.badge.fail, .badge.error { background: var(--fail); border-color: var(--fail); color: var(--on-status); }
.badge.running { background: var(--running); border-color: var(--running); color: var(--on-status); }
.badge.unavailable, .badge.recording { background: var(--warn); border-color: var(--warn); color: var(--on-status); }
.badge.pending { background: transparent; border: 1px solid var(--warn); color: var(--warn); }
.badge.skip, .badge.unknown, .badge.cancelled { background: transparent; color: var(--text-muted); border: 1px dashed var(--text-muted); }
@keyframes pulse-running { 0%, 100% { box-shadow: 0 0 0 0 var(--running); } 50% { box-shadow: 3px 3px 0 0 var(--running); } }
input[type="checkbox"], input[type="radio"] { accent-color: var(--acid); }
.dashboard-title { font-family: var(--display); font-weight: 400; font-size: 1.7rem; letter-spacing: 0.03em; text-transform: uppercase; }
.chart-card { border-width: 2px; }
.chart-card h3, .legend-item { font-family: var(--mono); text-transform: uppercase; letter-spacing: 0.08em; }

/* Navigation */
.site-header { border-bottom: 2px solid var(--border-strong); }
.site-nav { border-right: 2px solid var(--border-strong); }
.site-nav-link[aria-current="page"], .site-nav-link.has-current { background: var(--acid); color: var(--on-acid); font-weight: 700; }
.site-nav-link:focus-visible { outline-color: var(--acid); }
.site-nav-submenu { border: 2px solid var(--border-strong); box-shadow: 6px 6px 0 var(--pop); }
.mt-back-btn { border: 2px solid var(--border-strong); box-shadow: 3px 3px 0 var(--pop); }
.mt-back-btn[disabled] { box-shadow: none; }

/* Surfaces */
.run-item, .test-case, .run-meta-bar, .stat-item, .summary, .logs-content, .source-view { border-width: 2px; }
.run-item { transition: border-color 0.12s, transform 0.12s, box-shadow 0.12s; }
.run-item:hover { border-color: var(--border-strong); box-shadow: 5px 5px 0 var(--pop); transform: translate(-2px, -2px); }
.test-case { box-shadow: 6px 6px 0 var(--border); }
.test-case-header { border-bottom-width: 2px; }
.video-container, .stream-player { border: 2px solid var(--border-strong); box-shadow: 6px 6px 0 var(--pop); }
.stat-item.total .count { color: var(--text); }
.run-meta-item b { color: var(--accent); }

/* Buttons: secondary = ink outline that inverts; primary = acid fill + hard shadow */
.btn-secondary, .dl-btn, .setup-log-btn { background: transparent; border: 2px solid var(--border-strong); color: var(--text); font-weight: 700; transition: background 0.12s, color 0.12s; }
.btn-secondary:hover, .dl-btn:hover, .setup-log-btn:hover { background: var(--text); border-color: var(--text); color: var(--bg); }
.btn-run, .settings-save-btn, .save-btn, .config-save-all button {
    font-family: var(--mono); font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em;
    box-shadow: 4px 4px 0 var(--shadow); transition: transform 0.12s, box-shadow 0.12s;
}
.btn-run:hover:not(:disabled), .settings-save-btn:hover:not(:disabled), .save-btn:hover:not(:disabled),
.config-save-all button:hover:not(:disabled) { transform: translate(-2px, -2px); box-shadow: 6px 6px 0 var(--shadow); }
.btn-run:disabled, .settings-save-btn:disabled, .save-btn:disabled, .config-save-all button:disabled { box-shadow: none; transform: none; }

/* Inputs */
.settings-field input, .settings-field select, .stream-controls select { border-width: 2px; }
.settings-field input:focus, .settings-field select:focus, .stream-controls select:focus { border-color: var(--acid); box-shadow: 3px 3px 0 var(--pop); }

@media (prefers-reduced-motion: reduce) {
    .run-item, .btn-run, .settings-save-btn, .save-btn, .config-save-all button { transition: none; }
    .run-item:hover, .btn-run:hover:not(:disabled), .settings-save-btn:hover:not(:disabled),
    .save-btn:hover:not(:disabled), .config-save-all button:hover:not(:disabled) { transform: none; }
}
.mt-warning-banner { position: sticky; top: 0; z-index: 200; margin: 0 0 12px; padding: 10px 16px; background: color-mix(in srgb, var(--fail) 15%, var(--surface)); border: 1px solid var(--fail); color: var(--text); font-size: 0.85rem; }
.mt-warning-banner a { color: var(--fail); font-weight: 600; }
"""

# Shared by the settings pages (config, plugins, run-status). Each page adds only its own section's CSS on top.
SETTINGS_CSS = r"""
.settings-section { margin-bottom: 28px; }
.settings-section h3 { font-size: 0.95rem; font-weight: 600; margin-bottom: 12px; }
.settings-field { margin-bottom: 16px; }
.settings-field label { display: block; font-size: 0.8rem; color: var(--text-muted); margin-bottom: 4px; }
.settings-field input, .settings-field select {
    width: 100%;
    max-width: 480px;
    background: var(--card);
    border: 1px solid var(--border);
    color: var(--text);
    padding: 8px 12px;
    border-radius: 6px;
    font-size: 0.9rem;
}
.settings-field input:focus, .settings-field select:focus { outline: none; border-color: var(--accent); }
.settings-field input::placeholder { color: var(--text-muted); opacity: 0.6; }
.settings-field .hint { font-size: 0.75rem; color: var(--text-muted); margin-top: 4px; }
.settings-status { font-size: 0.75rem; min-height: 16px; margin-bottom: 12px; }
.settings-status.saved { color: var(--pass); }
.settings-status.error { color: var(--fail); }
.settings-actions { display: flex; gap: 10px; align-items: center; margin-bottom: 20px; }
.settings-actions button { padding: 8px 16px; }
"""

SHARED_JS = r"""
const currentSort = 'newest';
let videoSize = '100%';
let authConfig = { signed_in: false, username: '', role: '', native_back: false, web_runs_disabled: false };

// ── Who is signed in + viewer flags (from /api/auth/status) ──
function fetchAuthStatus() {
    return fetchJSON('/api/auth/status').then(function(cfg) {
        authConfig = cfg;
        renderDefaultPasswordBanner();
        return cfg;
    }).catch(function() {
        authConfig = {};
        return authConfig;
    });
}

// The session ended (logout elsewhere, password reset, user deleted).
function goToLogin() {
    const here = window.location.pathname + window.location.search;
    window.location.href = '/login' + (here && here !== '/' ? '?next=' + encodeURIComponent(here) : '');
}

function doLogout() {
    fetch('/api/logout', { method: 'POST' }).finally(function() {
        window.location.href = '/login';
    });
}

// Admins only, while the seeded admin/admin password is still in use.
function renderDefaultPasswordBanner() {
    let el = document.getElementById('mt-default-password-banner');
    if (!authConfig.default_password) {
        if (el) el.remove();
        return;
    }
    if (el) return;
    el = document.createElement('div');
    el.id = 'mt-default-password-banner';
    el.className = 'mt-warning-banner';
    el.setAttribute('role', 'alert');
    el.innerHTML = 'This admin account still uses the default password <code>admin</code>. ' +
        'Anyone on the network can sign in with it. <a href="/config#accountSection">Change it now</a>.';
    document.body.insertBefore(el, document.body.firstChild);
}

// ── Theme (dark by default; other themes are picked in Settings) ──
function applyTheme(theme) {
    if (theme && theme !== 'dark') {
        document.documentElement.setAttribute('data-theme', theme);
    } else {
        document.documentElement.removeAttribute('data-theme');
    }
}
// serve_page already stamps the saved theme on <html> before first paint.
// Don't re-apply a per-browser copy here: a browser whose copy is missing or
// stale stripped the light theme until /api/config answered (a dark flash on
// every page switch). The server setting is the only source.
Promise.resolve().then(() => fetchJSON('/api/config')).then(cfg => {
    applyTheme(cfg.theme);
}).catch(() => {});
function setTheme(theme) {
    theme = theme || 'dark';
    applyTheme(theme);
    fetch('/api/config', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({theme: theme})
    }).catch(() => {});
}

// ── Shared navigation (left sidebar) ──
const NAV_ICONS = {
    dashboard: '<rect x="3" y="3" width="7" height="9" rx="1"/><rect x="14" y="3" width="7" height="5" rx="1"/><rect x="14" y="12" width="7" height="9" rx="1"/><rect x="3" y="16" width="7" height="5" rx="1"/>',
    devices: '<rect x="7" y="2" width="10" height="20" rx="2"/><path d="M11 18h2"/>',
    upload: '<path d="M12 16V4"/><path d="m7 9 5-5 5 5"/><path d="M4 20h16"/>',
    settings: '<circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M4.9 4.9 7 7M17 17l2.1 2.1M4.9 19.1 7 17M17 7l2.1-2.1"/>',
    configuration: '<path d="M4 6h10M18 6h2M4 12h2M10 12h10M4 18h8M16 18h4"/><circle cx="16" cy="6" r="2"/><circle cx="8" cy="12" r="2"/><circle cx="14" cy="18" r="2"/>',
    collapse: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/>',
    back: '<path d="M19 12H5"/><path d="m12 19-7-7 7-7"/>',
    build: '<path d="M14.7 6.3a4 4 0 0 0-5.4 5.4L3 18l3 3 6.3-6.3a4 4 0 0 0 5.4-5.4l-2.6 2.6-2.4-.6-.6-2.4z"/>',
    plugins: '<rect x="3" y="9" width="8" height="8" rx="1"/><rect x="13" y="5" width="8" height="8" rx="1"/><path d="M11 11h4"/>',
    models: '<path d="M12 2 20 7 20 17 12 22 4 17 4 7Z"/><path d="M4 7 12 12 20 7M12 12v10"/>',
    status: '<path d="M3 12h4l3-6 4 12 3-6h5"/>',
    users: '<circle cx="9" cy="8" r="3"/><path d="M3 20c0-3.3 2.7-6 6-6s6 2.7 6 6"/><circle cx="17" cy="9" r="2.5"/><path d="M16 14.2c2.8.4 5 2.8 5 5.8"/>',
};
const NAV_LINKS = [
    { href: '/dashboard', label: 'Dashboard', icon: 'dashboard', paths: ['/', '/dashboard', '/test', '/test-b', '/logs', '/player'] },
    { href: '/stream', label: 'Devices', icon: 'devices', paths: ['/stream'] },
    { href: '/build', label: 'Build & Test', icon: 'build', paths: ['/build'], startsRun: true },
];
// The Settings sidebar opens its first entry.
const NAV_SETTINGS_LINKS = [
    { href: '/config', label: 'Configuration', icon: 'configuration', paths: ['/config'] },
    { href: '/plugins', label: 'Plugins', icon: 'plugins', paths: ['/plugins'] },
    { href: '/run-status', label: 'Run Status', icon: 'status', paths: ['/run-status'] },
    // Admins only (the server answers 403 to everyone else).
    { href: '/users', label: 'Users', icon: 'users', paths: ['/users'], adminOnly: true },
];

function navIcon(name) {
    return '<svg class="site-nav-icon" viewBox="0 0 24 24" aria-hidden="true">' + NAV_ICONS[name] + '</svg>';
}
function navLabel(label) {
    return '<span class="site-nav-label">' + escapeHtml(label) + '</span>';
}
function navLink(link, path) {
    return '<a class="site-nav-link"' + (link.paths.includes(path) ? ' aria-current="page"' : '') +
        ' href="' + link.href + '" title="' + escapeHtml(link.label) + '" aria-label="' + escapeHtml(link.label) + '">' +
        navIcon(link.icon) + navLabel(link.label) + '</a>';
}

function isNavCollapsed() {
    try { return localStorage.getItem('mt-nav-collapsed') === 'true'; } catch (e) { return false; }
}
function applyNavCollapsed(collapsed) {
    if (collapsed) document.documentElement.setAttribute('data-nav-collapsed', 'true');
    else document.documentElement.removeAttribute('data-nav-collapsed');
}
// Apply as early as possible so the page doesn't shift once the nav renders.
applyNavCollapsed(isNavCollapsed());

// The Settings flyout collapses once one of its items is clicked: the flag
// lives in localStorage so it survives the navigation to the settings page,
// and it is cleared when the pointer re-enters the Settings block (mouseenter),
// when keyboard focus enters it (focusin + :focus-visible), or when the
// Settings entry itself is clicked again.
function isSubmenuDismissed() {
    try { return localStorage.getItem('mt-submenu-dismissed') === 'true'; } catch (e) { return false; }
}
function setSubmenuDismissed(dismissed) {
    try { localStorage.setItem('mt-submenu-dismissed', dismissed ? 'true' : 'false'); } catch (e) {}
    if (dismissed) document.documentElement.setAttribute('data-submenu-dismissed', 'true');
    else document.documentElement.removeAttribute('data-submenu-dismissed');
}
// Apply on load so the flyout is already closed on the page we navigated to.
setSubmenuDismissed(isSubmenuDismissed());

function toggleNavCollapsed() {
    const collapsed = !isNavCollapsed();
    try { localStorage.setItem('mt-nav-collapsed', String(collapsed)); } catch (e) {}
    applyNavCollapsed(collapsed);
    renderNav();
}

// Flyout dismiss listeners are attached to the nav element only once per page
// (renderNav runs twice: the basic pass and the post-auth-status pass).
let navWired = false;

function renderNav() {
    const navEl = document.getElementById('site-nav');
    if (!navEl) return;
    const path = window.location.pathname;
    const collapsed = isNavCollapsed();
    const toggleLabel = collapsed ? 'Show labels' : 'Hide labels';
    const inSettings = NAV_SETTINGS_LINKS.some(l => l.paths.includes(path));
    // No back entry here: native-back pages get the floating in-view back
    // arrow instead (renderBackButton, below).
    navEl.innerHTML =
        NAV_LINKS.filter(l => !(l.startsRun && authConfig.web_runs_disabled))
            .map(l => navLink(l, path)).join('') +
        '<div class="site-nav-spacer"></div>' +
        '<button type="button" class="site-nav-link" id="site-nav-toggle" onclick="toggleNavCollapsed()" title="' + toggleLabel + '" aria-label="' + toggleLabel + '" aria-pressed="' + collapsed + '">' +
            navIcon('collapse') + navLabel(toggleLabel) + '</button>' +
        '<div class="site-nav-settings' + (inSettings ? ' in-section' : '') + '">' +
            '<a class="site-nav-link' + (inSettings ? ' has-current' : '') + '" href="' + NAV_SETTINGS_LINKS[0].href + '" title="Settings" aria-label="Settings">' +
                navIcon('settings') + navLabel('Settings') + '</a>' +
            '<div class="site-nav-submenu">' +
                NAV_SETTINGS_LINKS.filter(l => !l.adminOnly || authConfig.role === 'admin')
                    .map(l => navLink(l, path)).join('') +
            '</div>' +
        '</div>';
    // The click handler lives on the persistent nav element (attached once,
    // renderNav runs twice per page); the mouseenter listener must be re-attached
    // after every render because innerHTML replaces the settings div itself.
    if (!navWired) {
        navWired = true;
        navEl.addEventListener('click', (event) => {
            if (event.target.closest('.site-nav-submenu')) {
                // The user picked an item: collapse the flyout, on this page
                // and across the navigation to the settings page.
                setSubmenuDismissed(true);
            } else if (event.target.closest('.site-nav-settings > a')) {
                // The Settings entry itself was clicked: reopen for the next pick.
                setSubmenuDismissed(false);
            }
        });
    }
    const settingsEl = navEl.querySelector('.site-nav-settings');
    settingsEl.addEventListener('mouseenter', () => setSubmenuDismissed(false));
    // Keyboard: Enter on a link IS a click, so a keyboard pick also dismisses.
    // Tabbing back into the block (keyboard focus = :focus-visible) reopens it,
    // otherwise the override would hide it from keyboard users for good.
    settingsEl.addEventListener('focusin', (event) => {
        if (event.target.matches(':focus-visible')) setSubmenuDismissed(false);
    });
    if (typeof onNavReady === 'function') onNavReady();
}

// ── In-view back button (MT_NATIVE_BACK only) ──
// A floating arrow just right of the menu column, at the top-left of the
// page content itself — NOT inside the nav. The element is persistent
// (created once per page, reused by the second renderNav pass once the
// native_back flag is known). On the home page there is nothing to go
// back to, so the arrow renders greyed out and disabled rather than
// hidden, and its click handler stays inert.
function renderBackButton() {
    const path = window.location.pathname;
    if (!authConfig.native_back) {
        const stale = document.getElementById('mt-back-btn');
        if (stale) stale.remove();
        return;
    }
    const onHome = path === '/' || path === '/dashboard';
    let btn = document.getElementById('mt-back-btn');
    if (!btn) {
        btn = document.createElement('button');
        btn.id = 'mt-back-btn';
        btn.className = 'mt-back-btn';
        btn.type = 'button';
        btn.setAttribute('title', 'Back');
        btn.setAttribute('aria-label', 'Back');
        document.body.appendChild(btn);
    }
    btn.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true">' + NAV_ICONS.back + '</svg>';
    if (onHome) btn.setAttribute('disabled', '');
    else btn.removeAttribute('disabled');
    btn.__vtEnabled = !onHome;
    if (!btn.__vtWired) {
        btn.__vtWired = true;
        btn.addEventListener('click', function() { if (btn.__vtEnabled) history.back(); });
    }
}

// Auto-detect current page and mark the matching nav link as active.
// renderNav() runs immediately for the basic nav; it runs again once
// fetchAuthStatus() resolves so the native_back flag is known (the back
// button needs it too, so renderBackButton() runs in both passes).
document.addEventListener('DOMContentLoaded', () => {
    renderNav();
    renderBackButton();
    fetchAuthStatus().then(() => { renderNav(); renderBackButton(); });
});

// Load saved config. Wrapped in Promise.resolve().then(...) so that even a
// *synchronous* throw from fetchJSON/fetch (not just a rejected request)
// becomes a rejection here instead of an uncaught exception that would abort
// the rest of this script — including each page's own DOMContentLoaded logic.
Promise.resolve().then(() => fetchJSON('/api/config')).then(cfg => {
    if (cfg.video_size) {
        videoSize = cfg.video_size;
        applyVideoSize(videoSize);
    }
}).catch(() => {});

function applyVideoSize(size) {
    videoSize = size;
    document.querySelectorAll('.video-size-btn').forEach(btn => {
        btn.classList.toggle('active', btn.textContent === size);
    });
    const vp = document.querySelector('.video-panel');
    if (!vp) return;
    const vw = size.replace('%', 'vw');
    vp.style.width = vw;
    vp.style.maxWidth = vw;
    vp.querySelectorAll('.video-container').forEach(container => {
        container.style.width = '100%';
        container.style.maxWidth = '100%';
    });
}

function setVideoSize(size) {
    applyVideoSize(size);
    fetch('/api/config', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({video_size: size})
    }).catch(() => {});
}

function fetchJSON(url) {
    return fetch(url).then(r => {
        if (r.status === 401) { goToLogin(); throw new Error('Signed out'); }
        return r.json();
    });
}
// Calls onChange with {devices, error} now and whenever the controller's list changes.
function watchDevices(onChange) {
  const source = new EventSource('/api/devices/events');
  source.addEventListener('devices', e => onChange(JSON.parse(e.data)));
  source.onerror = () => onChange({devices: [], error: 'Lost the connection to the viewer.'});
}
function fetchText(url) { return fetch(url).then(r => r.text()); }
function escapeHtml(s) { const d = document.createElement('div'); d.textContent = s; return d.innerHTML; }
function formatSize(bytes) {
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1048576) return (bytes/1024).toFixed(1) + ' KB';
    return (bytes/1048576).toFixed(1) + ' MB';
}
"""
