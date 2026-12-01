package tui

import (
	"context"
	"strings"
	"testing"

	tea "charm.land/bubbletea/v2"
	"charm.land/lipgloss/v2"

	"github.com/daviddwlee84/discord-agent/lazy/internal/client"
)

type fake struct {
	guilds  []client.Guild
	calls   []string
	blocked bool
}

func s(v string) *string { return &v }

func (f *fake) Target() string { return "test.sock" }
func (f *fake) Status(context.Context) (client.Status, error) {
	return client.Status{Name: "Agent", Build: "abc", Workers: client.WorkerCounts{Max: 4}}, nil
}
func (f *fake) Guilds(context.Context, string) ([]client.Guild, error) { return f.guilds, nil }
func (f *fake) GuildEffective(_ context.Context, id string) (client.GuildEffective, error) {
	return client.GuildEffective{ID: id, Config: map[string]any{"default_tier": "public"}}, nil
}
func (f *fake) RegisterGuild(_ context.Context, id, _ string) (client.Guild, error) {
	f.calls = append(f.calls, "register "+id)
	return client.Guild{ID: id}, nil
}
func (f *fake) GuildAction(_ context.Context, id, action string) (client.Guild, error) {
	f.calls = append(f.calls, action+" "+id)
	return client.Guild{ID: id}, nil
}
func (f *fake) Sessions(context.Context, string, bool, int) ([]client.Session, error) {
	return []client.Session{{ID: "s1", Title: s("hello"), Tier: "public", Profile: "quick", Status: "active", Worker: s("busy")}}, nil
}
func (f *fake) SessionAction(_ context.Context, id, action string) (map[string]any, error) {
	f.calls = append(f.calls, action+" "+id)
	return nil, nil
}
func (f *fake) Jobs(context.Context, string, string) ([]client.Job, error) {
	return []client.Job{{ID: "j1", Name: "digest", Status: "active", Kind: "cron", Spec: "0 9 * * *"}}, nil
}
func (f *fake) JobAction(_ context.Context, id, action string) (map[string]any, error) {
	f.calls = append(f.calls, action+" "+id)
	return nil, nil
}
func (f *fake) DeleteJob(_ context.Context, id string) error {
	f.calls = append(f.calls, "delete "+id)
	return nil
}
func (f *fake) Events(ctx context.Context, _ []string, _ int64, _ func(client.Event)) error {
	<-ctx.Done()
	return nil
}

func run(m *Model, cmd tea.Cmd) {
	for cmd != nil {
		msg := cmd()
		if batch, ok := msg.(tea.BatchMsg); ok {
			for _, c := range batch {
				run(m, c)
			}
			return
		}
		if msg == nil {
			return
		}
		_, cmd = m.Update(msg)
	}
}

func press(m *Model, keys ...string) {
	for _, k := range keys {
		run(m, m.key(k))
	}
}

func setup() (*Model, *fake) {
	f := &fake{guilds: []client.Guild{
		{ID: "1", Name: s("Alpha"), Status: "active", Managed: "runtime"},
		{ID: "2", Name: s("Beta"), Status: "pending", Managed: "runtime"},
	}}
	m := New(f)
	m.Update(tea.WindowSizeMsg{Width: 100, Height: 30})
	run(m, m.load())
	return m, f
}

func TestSelectionFollowsIdentityAcrossRefresh(t *testing.T) {
	m, f := setup()
	press(m, "j")
	if m.panes[paneGuilds].selected != "2" {
		t.Fatalf("selected %q", m.panes[paneGuilds].selected)
	}
	f.guilds = append([]client.Guild{{ID: "0", Name: s("Zero"), Status: "active"}}, f.guilds...)
	run(m, m.load())
	if m.panes[paneGuilds].selected != "2" || m.panes[paneGuilds].cursor != 2 {
		t.Fatalf("after refresh: %+v", m.panes[paneGuilds])
	}
}

func TestDestructiveActionsConfirmAndNameTheTarget(t *testing.T) {
	m, f := setup()
	press(m, "j", "r") // Beta is pending: register needs a confirmation
	if m.confirm == nil || !strings.Contains(m.confirm.prompt, "Beta") {
		t.Fatalf("no confirmation naming Beta: %+v", m.confirm)
	}
	press(m, "n") // anything but y cancels
	if len(f.calls) != 0 {
		t.Fatalf("cancelled action ran: %v", f.calls)
	}
	press(m, "r", "y")
	if len(f.calls) != 1 || f.calls[0] != "register 2" {
		t.Fatalf("calls %v", f.calls)
	}
	press(m, "u") // not applicable to a pending server: ignored
	if len(f.calls) != 1 {
		t.Fatalf("unavailable action ran: %v", f.calls)
	}
	press(m, "3", "p") // pause needs no confirmation
	if f.calls[len(f.calls)-1] != "pause j1" {
		t.Fatalf("calls %v", f.calls)
	}
}

func TestFilterOwnsPrintableKeys(t *testing.T) {
	m, f := setup()
	press(m, "/", "b", "q", "r")
	if m.filter != "bqr" || !m.filtering || len(f.calls) != 0 {
		t.Fatalf("filter %q filtering %v calls %v", m.filter, m.filtering, f.calls)
	}
	press(m, "backspace", "backspace", "enter")
	if m.filter != "b" || len(m.panes[paneGuilds].rows) != 1 {
		t.Fatalf("filter %q rows %d", m.filter, len(m.panes[paneGuilds].rows))
	}
	press(m, "esc")
	if m.filter != "" || len(m.panes[paneGuilds].rows) != 2 {
		t.Fatalf("esc did not clear: %q", m.filter)
	}
}

func TestViewRendersAtSmallAndWideSizesWithoutColor(t *testing.T) {
	for _, size := range [][2]int{{80, 24}, {60, 20}, {160, 50}} {
		m, _ := setup()
		m.plain = true
		m.Update(tea.WindowSizeMsg{Width: size[0], Height: size[1]})
		out := m.View().Content
		if !strings.Contains(out, "Servers") || !strings.Contains(out, "▶") {
			t.Fatalf("%v: missing panes or cursor marker:\n%s", size, out)
		}
		for _, line := range strings.Split(out, "\n") {
			if w := lipgloss.Width(line); w > size[0] {
				t.Fatalf("%v: line wider than the terminal (%d): %q", size, w, line)
			}
		}
	}
}
