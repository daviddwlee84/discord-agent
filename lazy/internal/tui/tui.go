// Package tui is lazydcagent's dashboard: servers, conversations and schedules on the
// left, details of the selection on the right, the daemon's live events at the bottom.
//
// Interaction: see -> select -> act -> see the result. Arrows or j/k move, Tab or 1-3
// switches panes, / filters, ? shows every key, actions that change something ask for
// confirmation naming the exact target, and selections follow identity across refreshes.
package tui

import (
	"context"
	"fmt"
	"image/color"
	"os"
	"sort"
	"strings"
	"time"

	tea "charm.land/bubbletea/v2"
	"charm.land/lipgloss/v2"

	"github.com/daviddwlee84/discord-agent/lazy/internal/client"
)

// API is what the dashboard needs from the admin client (a fake in tests).
type API interface {
	Target() string
	Status(ctx context.Context) (client.Status, error)
	Guilds(ctx context.Context, status string) ([]client.Guild, error)
	GuildEffective(ctx context.Context, id string) (client.GuildEffective, error)
	RegisterGuild(ctx context.Context, id, maxTier string) (client.Guild, error)
	GuildAction(ctx context.Context, id, action string) (client.Guild, error)
	Sessions(ctx context.Context, guild string, active bool, limit int) ([]client.Session, error)
	SessionAction(ctx context.Context, id, action string) (map[string]any, error)
	Jobs(ctx context.Context, guild, status string) ([]client.Job, error)
	JobAction(ctx context.Context, id, action string) (map[string]any, error)
	DeleteJob(ctx context.Context, id string) error
	Events(ctx context.Context, topics []string, after int64, fn func(client.Event)) error
}

const (
	paneGuilds = iota
	paneSessions
	paneJobs
	paneCount
)

var paneNames = [paneCount]string{"Servers", "Conversations", "Schedules"}

const refreshEvery = 5 * time.Second
const maxEvents = 200

// row is one list entry: a stable id, the text shown, and a status word.
type row struct {
	id, text, state string
	detail          []string
}

type pane struct {
	rows     []row
	cursor   int
	selected string // identity of the selection, kept across refreshes
	offset   int
}

func (p *pane) set(rows []row) {
	p.rows = rows
	p.cursor = 0
	for i, r := range rows {
		if r.id == p.selected {
			p.cursor = i
			break
		}
	}
	p.sync()
}

func (p *pane) move(delta int) {
	if len(p.rows) == 0 {
		return
	}
	p.cursor = max(0, min(len(p.rows)-1, p.cursor+delta))
	p.sync()
}

func (p *pane) sync() {
	if len(p.rows) == 0 {
		p.selected = ""
		p.cursor = 0
		return
	}
	p.cursor = max(0, min(len(p.rows)-1, p.cursor))
	p.selected = p.rows[p.cursor].id
}

func (p *pane) current() *row {
	if len(p.rows) == 0 {
		return nil
	}
	return &p.rows[p.cursor]
}

type confirm struct {
	prompt string
	run    func() tea.Cmd
}

// Model is the dashboard state.
type Model struct {
	api       API
	ctx       context.Context
	cancel    context.CancelFunc
	width     int
	height    int
	focus     int
	panes     [paneCount]pane
	data      snapshot
	status    client.Status
	fresh     time.Time
	loading   bool
	err       string
	notice    string
	events    []string
	eventCh   chan client.Event
	confirm   *confirm
	filtering bool
	filter    string
	help      bool
	mouse     bool
	dark      bool
	plain     bool
	detail    map[string][]string // guild id -> effective config lines
}

type snapshot struct {
	guilds   []client.Guild
	sessions []client.Session
	jobs     []client.Job
}

// messages
type loadedMsg struct {
	snap   snapshot
	status client.Status
	err    error
}
type tickMsg time.Time
type eventMsg client.Event
type actionMsg struct {
	notice string
	err    error
}
type effectiveMsg struct {
	id    string
	lines []string
	err   error
}

// New builds the model; Run starts it.
func New(api API) *Model {
	ctx, cancel := context.WithCancel(context.Background())
	return &Model{api: api, ctx: ctx, cancel: cancel, mouse: true, dark: true, loading: true,
		plain: os.Getenv("NO_COLOR") != "", eventCh: make(chan client.Event, 256),
		detail: map[string][]string{}}
}

// Run opens the dashboard on the terminal.
func Run(api API) error {
	m := New(api)
	defer m.cancel()
	_, err := tea.NewProgram(m).Run()
	return err
}

func (m *Model) Init() tea.Cmd {
	go func() {
		for m.ctx.Err() == nil {
			_ = m.api.Events(m.ctx, nil, 0, func(e client.Event) {
				select {
				case m.eventCh <- e:
				default:
				}
			})
			select {
			case <-m.ctx.Done():
				return
			case <-time.After(3 * time.Second): // reconnect after the daemon restarts
			}
		}
	}()
	return tea.Batch(m.load(), m.waitEvent(), tick(), tea.RequestBackgroundColor)
}

func tick() tea.Cmd {
	return tea.Tick(refreshEvery, func(t time.Time) tea.Msg { return tickMsg(t) })
}

func (m *Model) waitEvent() tea.Cmd {
	return func() tea.Msg {
		select {
		case e := <-m.eventCh:
			return eventMsg(e)
		case <-m.ctx.Done():
			return nil
		}
	}
}

func (m *Model) load() tea.Cmd {
	api, ctx := m.api, m.ctx
	return func() tea.Msg {
		c, cancel := context.WithTimeout(ctx, 10*time.Second)
		defer cancel()
		var snap snapshot
		status, err := api.Status(c)
		if err == nil {
			snap.guilds, err = api.Guilds(c, "")
		}
		if err == nil {
			snap.sessions, err = api.Sessions(c, "", false, 100)
		}
		if err == nil {
			snap.jobs, err = api.Jobs(c, "", "")
		}
		return loadedMsg{snap: snap, status: status, err: err}
	}
}

func (m *Model) act(notice string, fn func(context.Context) error) tea.Cmd {
	ctx := m.ctx
	return func() tea.Msg {
		c, cancel := context.WithTimeout(ctx, 30*time.Second)
		defer cancel()
		return actionMsg{notice: notice, err: fn(c)}
	}
}

func (m *Model) effective(id string) tea.Cmd {
	api, ctx := m.api, m.ctx
	return func() tea.Msg {
		c, cancel := context.WithTimeout(ctx, 10*time.Second)
		defer cancel()
		eff, err := api.GuildEffective(c, id)
		if err != nil {
			return effectiveMsg{id: id, err: err}
		}
		cfg := eff.Config
		lines := []string{
			"default tier  " + show(cfg["default_tier"]) + "   max " + show(cfg["max_tier"]),
			"mode          " + show(cfg["mode"]) + "   when busy " + show(cfg["when_busy"]),
			"profiles      " + show(cfg["profiles"]),
			"limits        " + show(cfg["limits"]),
			"scheduler     " + show(cfg["scheduler"]),
			fmt.Sprintf("channels      %d configured", len(asMap(cfg["channels"]))),
		}
		for _, w := range eff.Warnings {
			lines = append(lines, "! "+w)
		}
		return effectiveMsg{id: id, lines: lines}
	}
}

func asMap(v any) map[string]any {
	if m, ok := v.(map[string]any); ok {
		return m
	}
	return nil
}

// -- update ----------------------------------------------------------------------------

func (m *Model) Update(msg tea.Msg) (tea.Model, tea.Cmd) {
	switch msg := msg.(type) {
	case tea.WindowSizeMsg:
		m.width, m.height = msg.Width, msg.Height
	case tea.BackgroundColorMsg:
		m.dark = msg.IsDark()
	case tickMsg:
		return m, tea.Batch(m.load(), tick())
	case loadedMsg:
		m.loading = false
		if msg.err != nil {
			m.err = msg.err.Error() // keep showing the previous data
			return m, nil
		}
		m.err = ""
		m.data, m.status, m.fresh = msg.snap, msg.status, time.Now()
		m.rebuild()
		return m, m.selectionChanged()
	case eventMsg:
		m.addEvent(client.Event(msg))
		cmds := []tea.Cmd{m.waitEvent()}
		if msg.Topic != "usage" {
			cmds = append(cmds, m.load())
		}
		return m, tea.Batch(cmds...)
	case actionMsg:
		if msg.err != nil {
			m.notice, m.err = "", msg.err.Error()
		} else {
			m.notice, m.err = msg.notice, ""
		}
		return m, m.load()
	case effectiveMsg:
		if msg.err == nil {
			m.detail[msg.id] = msg.lines
		}
	case tea.MouseClickMsg:
		return m, m.click(msg.Mouse())
	case tea.MouseWheelMsg:
		if msg.Mouse().Button == tea.MouseWheelUp {
			m.panes[m.focus].move(-1)
		} else {
			m.panes[m.focus].move(1)
		}
		return m, m.selectionChanged()
	case tea.KeyPressMsg:
		return m, m.key(msg.String())
	}
	return m, nil
}

func (m *Model) addEvent(e client.Event) {
	guild := ""
	if e.GuildID != nil {
		guild = " " + *e.GuildID
	}
	parts := make([]string, 0, len(e.Data))
	for k, v := range e.Data {
		if v != nil {
			parts = append(parts, k+"="+show(v))
		}
	}
	sort.Strings(parts)
	line := fmt.Sprintf("%s %-8s %-9s%s %s", time.Now().Format("15:04:05"), e.Topic, e.Type,
		guild, strings.Join(parts, " "))
	m.events = append(m.events, line)
	if len(m.events) > maxEvents {
		m.events = m.events[len(m.events)-maxEvents:]
	}
}

func (m *Model) selectionChanged() tea.Cmd {
	if m.focus == paneGuilds {
		if r := m.panes[paneGuilds].current(); r != nil {
			if _, ok := m.detail[r.id]; !ok {
				return m.effective(r.id)
			}
		}
	}
	return nil
}

func (m *Model) key(k string) tea.Cmd {
	// A modal or the filter field owns every key first.
	if m.confirm != nil {
		switch k {
		case "y", "Y", "enter":
			run := m.confirm.run
			m.confirm = nil
			return run()
		default:
			m.confirm = nil
			m.notice = "cancelled"
		}
		return nil
	}
	if m.filtering {
		switch k {
		case "esc":
			m.filtering, m.filter = false, ""
		case "enter":
			m.filtering = false
		case "backspace":
			if r := []rune(m.filter); len(r) > 0 {
				m.filter = string(r[:len(r)-1])
			}
		default:
			if len([]rune(k)) == 1 {
				m.filter += k
			} else if k == "space" {
				m.filter += " "
			}
		}
		m.rebuild()
		return nil
	}
	if m.help {
		m.help = false
		return nil
	}
	p := &m.panes[m.focus]
	switch k {
	case "q", "ctrl+c":
		m.cancel()
		return tea.Quit
	case "?":
		m.help = true
	case "tab":
		m.focus = (m.focus + 1) % paneCount
		return m.selectionChanged()
	case "shift+tab":
		m.focus = (m.focus + paneCount - 1) % paneCount
		return m.selectionChanged()
	case "1", "2", "3":
		m.focus = int(k[0] - '1')
		return m.selectionChanged()
	case "up", "k":
		p.move(-1)
		return m.selectionChanged()
	case "down", "j":
		p.move(1)
		return m.selectionChanged()
	case "home", "g":
		p.move(-len(p.rows))
		return m.selectionChanged()
	case "end", "G":
		p.move(len(p.rows))
		return m.selectionChanged()
	case "/":
		m.filtering, m.filter = true, ""
	case "esc":
		m.filter, m.notice = "", ""
		m.rebuild()
	case "ctrl+r", "R":
		m.loading = true
		return m.load()
	case "m":
		m.mouse = !m.mouse
		m.notice = map[bool]string{true: "mouse on", false: "mouse off: select text with the terminal"}[m.mouse]
	default:
		return m.action(k)
	}
	return nil
}

// actions lists what a key does in the focused pane (also used by the footer and help).
func (m *Model) actions() [][2]string {
	r := m.panes[m.focus].current()
	switch m.focus {
	case paneGuilds:
		if r == nil {
			return nil
		}
		switch r.state {
		case "pending":
			return [][2]string{{"r", "register"}, {"b", "block"}}
		case "active":
			return [][2]string{{"b", "block"}, {"l", "leave"}}
		case "blocked":
			return [][2]string{{"u", "unblock"}}
		}
	case paneSessions:
		if r != nil && r.state != "-" {
			return [][2]string{{"x", "abort"}, {"c", "close worker"}}
		}
	case paneJobs:
		if r == nil {
			return nil
		}
		if r.state == "paused" {
			return [][2]string{{"p", "resume"}, {"n", "run now"}, {"d", "delete"}}
		}
		return [][2]string{{"p", "pause"}, {"n", "run now"}, {"d", "delete"}}
	}
	return nil
}

func (m *Model) allowed(k string) bool {
	for _, a := range m.actions() {
		if a[0] == k {
			return true
		}
	}
	return false
}

func (m *Model) ask(prompt string, notice string, fn func(context.Context) error) tea.Cmd {
	m.confirm = &confirm{prompt: prompt, run: func() tea.Cmd { return m.act(notice, fn) }}
	return nil
}

func (m *Model) action(k string) tea.Cmd {
	r := m.panes[m.focus].current()
	if r == nil || !m.allowed(k) {
		return nil
	}
	id, label := r.id, r.text
	api := m.api
	switch m.focus {
	case paneGuilds:
		switch k {
		case "r":
			return m.ask(fmt.Sprintf("Register %s? The bot starts answering there at its default tier.", label),
				"registered "+label, func(c context.Context) error { _, err := api.RegisterGuild(c, id, ""); return err })
		case "b":
			return m.ask(fmt.Sprintf("Block %s? The bot goes silent there.", label), "blocked "+label,
				func(c context.Context) error { _, err := api.GuildAction(c, id, "block"); return err })
		case "u":
			return m.act("unblocked "+label, func(c context.Context) error {
				_, err := api.GuildAction(c, id, "unblock")
				return err
			})
		case "l":
			return m.ask(fmt.Sprintf("Leave %s? Someone must invite the bot again to undo this.", label),
				"left "+label, func(c context.Context) error { _, err := api.GuildAction(c, id, "leave"); return err })
		}
	case paneSessions:
		switch k {
		case "x":
			return m.ask(fmt.Sprintf("Stop the current run of %s and drop its queue?", id), "stopped "+id,
				func(c context.Context) error { _, err := api.SessionAction(c, id, "abort"); return err })
		case "c":
			return m.act("closed worker of "+id, func(c context.Context) error {
				_, err := api.SessionAction(c, id, "release")
				return err
			})
		}
	case paneJobs:
		switch k {
		case "p":
			verb := "pause"
			if r.state == "paused" {
				verb = "resume"
			}
			return m.act(verb+"d "+id, func(c context.Context) error { _, err := api.JobAction(c, id, verb); return err })
		case "n":
			return m.ask(fmt.Sprintf("Run %s now? It posts in its channel.", label), "started "+id,
				func(c context.Context) error { _, err := api.JobAction(c, id, "run"); return err })
		case "d":
			return m.ask(fmt.Sprintf("Delete schedule %s (%s)? This cannot be undone.", id, label), "deleted "+id,
				func(c context.Context) error { return api.DeleteJob(c, id) })
		}
	}
	return nil
}

func (m *Model) click(mouse tea.Mouse) tea.Cmd {
	if !m.mouse || m.width == 0 {
		return nil
	}
	left, heights, top := m.leftWidth(), m.paneHeights(), 1
	if mouse.X >= left {
		return nil
	}
	for i, h := range heights {
		if mouse.Y >= top && mouse.Y < top+h {
			m.focus = i
			index := mouse.Y - top - 1 + m.panes[i].offset
			if index >= 0 && index < len(m.panes[i].rows) {
				m.panes[i].cursor = index
				m.panes[i].sync()
			}
			return m.selectionChanged()
		}
		top += h
	}
	return nil
}

// -- data to rows ----------------------------------------------------------------------

func strp(p *string) string {
	if p == nil || *p == "" {
		return "-"
	}
	return *p
}

func ago(ts float64) string {
	d := time.Since(time.Unix(int64(ts), 0))
	switch {
	case d < time.Minute:
		return fmt.Sprintf("%ds", int(d.Seconds()))
	case d < time.Hour:
		return fmt.Sprintf("%dm", int(d.Minutes()))
	case d < 48*time.Hour:
		return fmt.Sprintf("%dh", int(d.Hours()))
	}
	return fmt.Sprintf("%dd", int(d.Hours()/24))
}

func (m *Model) matches(text string) bool {
	return m.filter == "" || strings.Contains(strings.ToLower(text), strings.ToLower(m.filter))
}

func (m *Model) rebuild() {
	names := map[string]string{}
	var guilds []row
	for _, g := range m.data.guilds {
		names[g.ID] = g.Label()
		text := g.Label()
		if !m.matches(text + " " + g.ID) {
			continue
		}
		guilds = append(guilds, row{id: g.ID, text: text, state: g.Status, detail: []string{
			"id            " + g.ID, "status        " + g.Status, "max tier      " + strp(g.MaxTier),
			"managed       " + g.Managed, fmt.Sprintf("version       %d", g.ConfigVersion)}})
	}
	var sessions []row
	for _, s := range m.data.sessions {
		title := strp(s.Title)
		guild := "-"
		if s.GuildID != nil {
			guild = names[*s.GuildID]
			if guild == "" {
				guild = *s.GuildID
			}
		}
		if !m.matches(title + " " + s.ID + " " + guild) {
			continue
		}
		state := strp(s.Worker)
		sessions = append(sessions, row{id: s.ID, text: title, state: state, detail: []string{
			"session       " + s.ID, "title         " + title, "server        " + guild,
			"tier/profile  " + s.Tier + " / " + s.Profile, "surface       " + s.Surface,
			"status        " + s.Status + "   worker " + state, "last active   " + ago(s.LastActive) + " ago",
			"thread        " + strp(s.ThreadID), "forked from   " + strp(s.ForkedFrom)}})
	}
	var jobs []row
	for _, j := range m.data.jobs {
		if !m.matches(j.Name + " " + j.ID + " " + j.Spec) {
			continue
		}
		next := "-"
		if j.NextRunAt != nil {
			next = time.Unix(int64(*j.NextRunAt), 0).Format("01-02 15:04")
		}
		jobs = append(jobs, row{id: j.ID, text: j.Name, state: j.Status, detail: []string{
			"job           " + j.ID, "name          " + j.Name, "kind          " + j.Kind + "  " + j.Spec + "  " + j.TZ,
			"status        " + j.Status + fmt.Sprintf("   failures %d", j.Failures), "next run      " + next,
			"channel       " + j.ChannelID + "   tier " + j.Tier, "created by    " + j.CreatedBy + " via " + j.CreatedVia,
			"prompt        " + firstLine(j.Prompt)}})
	}
	m.panes[paneGuilds].set(guilds)
	m.panes[paneSessions].set(sessions)
	m.panes[paneJobs].set(jobs)
}

func firstLine(s string) string {
	line, _, _ := strings.Cut(s, "\n")
	return line
}

// -- view ------------------------------------------------------------------------------

type theme struct {
	border, focus, title, dim, good, warn, bad, cursor, accent lipgloss.Style
}

func (m *Model) theme() theme {
	if m.plain {
		s := lipgloss.NewStyle()
		return theme{border: s, focus: s.Bold(true), title: s.Bold(true), dim: s, good: s,
			warn: s, bad: s, cursor: s.Bold(true), accent: s.Bold(true)}
	}
	ld := lipgloss.LightDark(m.dark)
	c := func(light, dark string) color.Color { return ld(lipgloss.Color(light), lipgloss.Color(dark)) }
	return theme{
		border: lipgloss.NewStyle().Foreground(c("#9aa0a6", "#5f6368")),
		focus:  lipgloss.NewStyle().Foreground(c("#1a73e8", "#8ab4f8")),
		title:  lipgloss.NewStyle().Bold(true),
		dim:    lipgloss.NewStyle().Foreground(c("#5f6368", "#9aa0a6")),
		good:   lipgloss.NewStyle().Foreground(c("#188038", "#81c995")),
		warn:   lipgloss.NewStyle().Foreground(c("#b06000", "#fdd663")),
		bad:    lipgloss.NewStyle().Foreground(c("#c5221f", "#f28b82")),
		cursor: lipgloss.NewStyle().Bold(true).Foreground(c("#1a73e8", "#8ab4f8")),
		accent: lipgloss.NewStyle().Bold(true).Foreground(c("#1a73e8", "#8ab4f8")),
	}
}

func (t theme) state(s string) lipgloss.Style {
	switch s {
	case "active", "idle":
		return t.good
	case "pending", "busy", "paused":
		return t.warn
	case "blocked", "failed", "left":
		return t.bad
	}
	return t.dim
}

func (m *Model) leftWidth() int {
	if m.width < 80 {
		return m.width
	}
	return max(32, m.width*2/5)
}

func (m *Model) bodyHeight() int {
	events := 6
	if m.height < 24 {
		events = 3
	}
	return max(6, m.height-2-events)
}

func (m *Model) paneHeights() []int {
	total := m.bodyHeight()
	if m.width < 80 {
		total = total / 2
	}
	h := total / paneCount
	return []int{h, h, total - 2*h}
}

func (m *Model) View() tea.View {
	if m.width == 0 {
		v := tea.NewView("loading…")
		v.AltScreen = true
		return v
	}
	t := m.theme()
	var body string
	if m.help {
		body = m.helpView(t)
	} else {
		body = m.mainView(t)
	}
	header := t.title.Render(" lazydcagent ") + t.dim.Render(truncate(m.headerText(), m.width-14))
	v := tea.NewView(lipgloss.JoinVertical(lipgloss.Left, header, body, m.footer(t)))
	v.AltScreen = true
	if m.mouse {
		v.MouseMode = tea.MouseModeCellMotion
	}
	v.WindowTitle = "lazydcagent"
	return v
}

func (m *Model) headerText() string {
	s := m.status
	if s.Name == "" {
		return m.api.Target()
	}
	disc := "discord ✓"
	if !s.Discord.Connected {
		disc = "discord ✗"
	}
	return fmt.Sprintf("%s · build %s · %s · workers %d/%d (%d busy) · %s", s.Name, s.Build, disc,
		s.Workers.Live, s.Workers.Max, s.Workers.Busy, m.api.Target())
}

// box draws a rounded frame of outer width w and height h with the title in the top
// border. The top line is built here (not overlaid on a rendered border) so styled
// borders stay intact.
func (m *Model) box(t theme, title string, focused bool, lines []string, w, h int) string {
	borderStyle := t.border
	marker, titleStyle := "  ", t.title
	if focused {
		borderStyle, marker, titleStyle = t.focus, "● ", t.accent
	}
	w, h = max(4, w), max(3, h)
	inner := w - 2
	head := truncate(marker+title, max(1, inner-2))
	fill := inner - 1 - lipgloss.Width(head)
	top := borderStyle.Render("╭─") + titleStyle.Render(head) + borderStyle.Render(strings.Repeat("─", max(0, fill))+"╮")
	body := lipgloss.NewStyle().Border(lipgloss.RoundedBorder(), false, true, true, true).
		BorderForeground(borderStyle.GetForeground()).Width(w).Height(h - 1).MaxHeight(h - 1)
	rows := max(1, h-2)
	if len(lines) > rows {
		lines = lines[:rows]
	}
	for i, l := range lines {
		lines[i] = truncate(l, inner)
	}
	return top + "\n" + body.Render(strings.Join(lines, "\n"))
}

// show formats a config value for people: maps as key=value without empty entries.
func show(v any) string {
	switch val := v.(type) {
	case nil:
		return "-"
	case map[string]any:
		keys := make([]string, 0, len(val))
		for k, x := range val {
			if x != nil {
				keys = append(keys, k)
			}
		}
		sort.Strings(keys)
		parts := make([]string, 0, len(keys))
		for _, k := range keys {
			parts = append(parts, k+"="+show(val[k]))
		}
		if len(parts) == 0 {
			return "-"
		}
		return strings.Join(parts, " ")
	case []any:
		parts := make([]string, 0, len(val))
		for _, x := range val {
			parts = append(parts, show(x))
		}
		return strings.Join(parts, ",")
	case float64:
		if val == float64(int64(val)) {
			return fmt.Sprintf("%d", int64(val))
		}
		return fmt.Sprintf("%g", val)
	}
	return fmt.Sprint(v)
}

func truncate(s string, w int) string {
	if w <= 1 {
		return ""
	}
	if lipgloss.Width(s) <= w {
		return s
	}
	r := []rune(s)
	for len(r) > 0 && lipgloss.Width(string(r))+1 > w {
		r = r[:len(r)-1]
	}
	return string(r) + "…"
}

func (m *Model) listLines(t theme, i, w, h int) []string {
	p := &m.panes[i]
	inner := max(1, h-2)
	if p.cursor < p.offset {
		p.offset = p.cursor
	}
	if p.cursor >= p.offset+inner {
		p.offset = p.cursor - inner + 1
	}
	if len(p.rows) == 0 {
		empty := map[int]string{paneGuilds: "no servers yet: invite the bot", paneSessions: "no conversations yet",
			paneJobs: "no schedules: /schedule add in Discord"}[i]
		if m.loading {
			empty = "loading…"
		} else if m.filter != "" {
			empty = "nothing matches /" + m.filter
		}
		return []string{t.dim.Render(empty)}
	}
	var lines []string
	for idx := p.offset; idx < len(p.rows) && idx < p.offset+inner; idx++ {
		r := p.rows[idx]
		mark := "  "
		if idx == p.cursor {
			mark = "▶ "
		}
		state := fmt.Sprintf("%-8s", r.state)
		text := truncate(r.text, w-4-9)
		line := mark + t.state(r.state).Render(state) + " " + text
		if idx == p.cursor && i == m.focus {
			line = t.cursor.Render(mark) + t.state(r.state).Render(state) + " " + t.cursor.Render(text)
		}
		lines = append(lines, line)
	}
	return lines
}

func (m *Model) mainView(t theme) string {
	left := m.leftWidth()
	heights := m.paneHeights()
	var boxes []string
	for i := 0; i < paneCount; i++ {
		title := fmt.Sprintf("%d %s (%d)", i+1, paneNames[i], len(m.panes[i].rows))
		boxes = append(boxes, m.box(t, title, i == m.focus, m.listLines(t, i, left-2, heights[i]), left-2, heights[i]))
	}
	column := lipgloss.JoinVertical(lipgloss.Left, boxes...)
	detailW := m.width - left - 2
	detailH := m.bodyHeight()
	if m.width < 80 {
		detailW, detailH = m.width-2, m.bodyHeight()-heights[0]-heights[1]-heights[2]
	}
	detail := m.box(t, "Details", false, m.detailLines(t, detailW), detailW, max(3, detailH))
	var body string
	if m.width < 80 {
		body = lipgloss.JoinVertical(lipgloss.Left, column, detail)
	} else {
		body = lipgloss.JoinHorizontal(lipgloss.Top, column, detail)
	}
	events := m.events
	evH := m.height - 2 - lipgloss.Height(body) - 2
	if evH < 1 {
		return body
	}
	if len(events) > evH {
		events = events[len(events)-evH:]
	}
	var evLines []string
	for _, e := range events {
		evLines = append(evLines, t.dim.Render(truncate(e, m.width-4)))
	}
	if len(evLines) == 0 {
		evLines = []string{t.dim.Render("waiting for events…")}
	}
	return lipgloss.JoinVertical(lipgloss.Left, body, m.box(t, "Events (live)", false, evLines, m.width-2, evH+2))
}

func (m *Model) detailLines(t theme, w int) []string {
	r := m.panes[m.focus].current()
	if r == nil {
		return []string{t.dim.Render("nothing selected")}
	}
	var lines []string
	if acts := m.actions(); len(acts) > 0 { // what can be done here comes first
		var keys []string
		for _, a := range acts {
			keys = append(keys, t.accent.Render(a[0])+" "+a[1])
		}
		lines = append(lines, strings.Join(keys, "   "), "")
	}
	for _, l := range r.detail {
		lines = append(lines, truncate(l, w-2))
	}
	if m.focus == paneGuilds {
		if extra, ok := m.detail[r.id]; ok {
			lines = append(lines, "", t.title.Render("effective settings"))
			for _, l := range extra {
				style := lipgloss.NewStyle()
				if strings.HasPrefix(l, "!") {
					style = t.warn
				}
				lines = append(lines, style.Render(truncate(l, w-2)))
			}
		}
	}
	return lines
}

func (m *Model) footer(t theme) string {
	if m.confirm != nil {
		return t.warn.Render("? "+m.confirm.prompt) + t.dim.Render("  [y/N]")
	}
	if m.filtering {
		return t.accent.Render("/") + m.filter + t.cursor.Render("█") + t.dim.Render("  enter keep · esc clear")
	}
	state := ""
	switch {
	case m.err != "":
		state = t.bad.Render("✗ " + truncate(m.err, m.width/2))
	case m.notice != "":
		state = t.good.Render("✓ " + m.notice)
	case !m.fresh.IsZero():
		state = t.dim.Render("updated " + ago(float64(m.fresh.Unix())) + " ago")
	}
	keys := "j/k move · tab pane · / filter · R refresh · ? help · q quit"
	if m.filter != "" {
		keys = "filter /" + m.filter + " (esc clears) · " + keys
	}
	return state + "  " + t.dim.Render(truncate(keys, max(10, m.width-lipgloss.Width(state)-2)))
}

func (m *Model) helpView(t theme) string {
	rows := [][2]string{
		{"↑/↓  j/k", "move in the focused pane"}, {"g / G", "first / last row"},
		{"tab / shift+tab, 1-3", "switch panes"}, {"/", "filter all panes (esc clears)"},
		{"R  ctrl+r", "refresh now (also every 5 s and on events)"}, {"m", "toggle mouse capture"},
		{"Servers", "r register · b block · u unblock · l leave"},
		{"Conversations", "x stop the run · c close the idle worker"},
		{"Schedules", "p pause/resume · n run now · d delete"},
		{"?", "this help (any key closes)"}, {"q  ctrl+c", "quit"},
	}
	var lines []string
	for _, r := range rows {
		lines = append(lines, t.accent.Render(fmt.Sprintf("%-22s", r[0]))+" "+r[1])
	}
	lines = append(lines, "", t.dim.Render("Every action here is also a subcommand: lazydcagent --help"))
	return m.box(t, "Keys", true, lines, m.width-2, max(len(lines)+2, m.height-3))
}
