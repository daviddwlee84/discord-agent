// Package cli is lazydcagent's command tree: scriptable subcommands that mirror the admin
// API, and the dashboard when run bare in a terminal.
package cli

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"runtime/debug"
	"sort"
	"strconv"
	"strings"
	"text/tabwriter"
	"time"

	"github.com/charmbracelet/x/term"
	"github.com/spf13/cobra"

	"github.com/daviddwlee84/discord-agent/lazy/internal/client"
	"github.com/daviddwlee84/discord-agent/lazy/internal/tui"
)

// Version is set with -ldflags "-X .../cli.Version=v0.1.0".
var Version = ""

// ExitError carries an exit code: 1 for refused or failed operations, 2 for usage.
type ExitError struct {
	Code int
	Err  error
}

func (e *ExitError) Error() string { return e.Err.Error() }

type app struct {
	cfg    client.Config
	json   bool
	out    io.Writer
	errOut io.Writer
}

func (a *app) client() (*client.Client, error) {
	c, err := client.New(a.cfg)
	if err != nil {
		return nil, &ExitError{1, err}
	}
	return c, nil
}

func (a *app) ctx() (context.Context, context.CancelFunc) {
	return context.WithTimeout(context.Background(), 60*time.Second)
}

// emit prints v as JSON (--json) or with the table function.
func (a *app) emit(v any, table func(w *tabwriter.Writer)) error {
	if a.json {
		enc := json.NewEncoder(a.out)
		enc.SetIndent("", "  ")
		return enc.Encode(v)
	}
	w := tabwriter.NewWriter(a.out, 0, 2, 2, ' ', 0)
	table(w)
	return w.Flush()
}

func str(p *string) string {
	if p == nil {
		return "-"
	}
	return *p
}

func when(ts *float64) string {
	if ts == nil {
		return "-"
	}
	return time.Unix(int64(*ts), 0).Format("2006-01-02 15:04")
}

func version() string {
	if Version != "" {
		return Version
	}
	if info, ok := debug.ReadBuildInfo(); ok && info.Main.Version != "" {
		return info.Main.Version
	}
	return "dev"
}

// Root builds the command tree.
func Root() *cobra.Command {
	a := &app{out: os.Stdout, errOut: os.Stderr}
	root := &cobra.Command{
		Use:   "lazydcagent",
		Short: "Manage a discord-agent daemon: servers, conversations, schedules, usage",
		Long: "lazydcagent talks to a running discord-agent daemon over its admin API (a Unix\n" +
			"socket in $DAGENT_HOME/run, or --addr through an SSH tunnel).\n\n" +
			"Run it bare in a terminal for the dashboard; every view also has a scriptable\n" +
			"subcommand with --json.",
		SilenceUsage:  true,
		SilenceErrors: true,
		Version:       version(),
		RunE: func(cmd *cobra.Command, args []string) error {
			interactive := term.IsTerminal(os.Stdin.Fd()) && term.IsTerminal(os.Stdout.Fd())
			if a.json {
				return &ExitError{2, errors.New("the dashboard has no JSON output; use a subcommand")}
			}
			if !interactive {
				return cmd.Help()
			}
			c, err := a.client()
			if err != nil {
				return err
			}
			return tui.Run(c)
		},
	}
	flags := root.PersistentFlags()
	flags.StringVar(&a.cfg.Socket, "socket", "", "admin socket (default $DAGENT_HOME/run/admin.sock)")
	flags.StringVar(&a.cfg.Addr, "addr", "", "host:port of the admin API instead of the socket")
	flags.StringVar(&a.cfg.TokenFile, "token-file", "", "admin token file (default $DAGENT_HOME/secrets/admin_token)")
	flags.BoolVar(&a.json, "json", false, "machine-readable output")
	root.AddCommand(statusCmd(a), guildsCmd(a), sessionsCmd(a), workersCmd(a), jobsCmd(a),
		draftsCmd(a), memoryCmd(a), usageCmd(a), auditCmd(a), modelsCmd(a), policyCmd(a),
		eventsCmd(a), upgradeCmd(a), dashboardCmd(a))
	return root
}

func dashboardCmd(a *app) *cobra.Command {
	return &cobra.Command{Use: "dashboard", Short: "Open the dashboard", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			if !term.IsTerminal(os.Stdout.Fd()) {
				return &ExitError{2, errors.New("the dashboard needs a terminal")}
			}
			c, err := a.client()
			if err != nil {
				return err
			}
			return tui.Run(c)
		}}
}

func statusCmd(a *app) *cobra.Command {
	return &cobra.Command{Use: "status", Short: "Daemon status", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			c, err := a.client()
			if err != nil {
				return err
			}
			ctx, cancel := a.ctx()
			defer cancel()
			s, err := c.Status(ctx)
			if err != nil {
				return &ExitError{1, err}
			}
			return a.emit(s, func(w *tabwriter.Writer) {
				fmt.Fprintf(w, "name\t%s\nbuild\t%s\nuptime\t%s\n", s.Name, s.Build,
					(time.Duration(s.UptimeS) * time.Second).String())
				fmt.Fprintf(w, "discord\tconnected=%v\n", s.Discord.Connected)
				fmt.Fprintf(w, "workers\t%d/%d (%d busy)\n", s.Workers.Live, s.Workers.Max, s.Workers.Busy)
				fmt.Fprintf(w, "guilds\tactive %d · pending %d · blocked %d\n", s.Guilds["active"],
					s.Guilds["pending"], s.Guilds["blocked"])
				fmt.Fprintf(w, "jobs\tactive %d\ntiers\t%s\nprofiles\t%s\n", s.Jobs["active"],
					strings.Join(s.Tiers, " < "), strings.Join(s.Profiles, ", "))
			})
		}}
}

func guildsCmd(a *app) *cobra.Command {
	cmd := &cobra.Command{Use: "guilds", Aliases: []string{"guild", "servers"},
		Short: "Servers: list, show, register, block, unblock, leave, set"}
	var status string
	list := &cobra.Command{Use: "list", Short: "List servers", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			c, err := a.client()
			if err != nil {
				return err
			}
			ctx, cancel := a.ctx()
			defer cancel()
			gs, err := c.Guilds(ctx, status)
			if err != nil {
				return &ExitError{1, err}
			}
			return a.emit(gs, func(w *tabwriter.Writer) {
				fmt.Fprintln(w, "ID\tNAME\tSTATUS\tMAX TIER\tMANAGED")
				for _, g := range gs {
					fmt.Fprintf(w, "%s\t%s\t%s\t%s\t%s\n", g.ID, g.Label(), g.Status, str(g.MaxTier), g.Managed)
				}
			})
		}}
	list.Flags().StringVar(&status, "status", "", "pending, active, blocked or left")
	show := &cobra.Command{Use: "show <id>", Short: "Effective settings of a server", Args: cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			c, err := a.client()
			if err != nil {
				return err
			}
			ctx, cancel := a.ctx()
			defer cancel()
			g, err := c.GuildEffective(ctx, args[0])
			if err != nil {
				return &ExitError{1, err}
			}
			a.json = true
			return a.emit(g, nil)
		}}
	var maxTier string
	register := &cobra.Command{Use: "register <id>", Short: "Activate a server", Args: cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			return a.guildCall(func(ctx context.Context, c *client.Client) (client.Guild, error) {
				return c.RegisterGuild(ctx, args[0], maxTier)
			})
		}}
	register.Flags().StringVar(&maxTier, "max-tier", "", "highest tier allowed in this server")
	cmd.AddCommand(list, show, register)
	for _, action := range []string{"block", "unblock", "leave"} {
		action := action
		cmd.AddCommand(&cobra.Command{Use: action + " <id>", Short: strings.ToUpper(action[:1]) + action[1:] + " a server",
			Args: cobra.ExactArgs(1), RunE: func(cmd *cobra.Command, args []string) error {
				return a.guildCall(func(ctx context.Context, c *client.Client) (client.Guild, error) {
					return c.GuildAction(ctx, args[0], action)
				})
			}})
	}
	var ifMatch int
	set := &cobra.Command{Use: "set <id> <key> <json-value>",
		Short: "Change one setting, e.g. `set 123 limits.daily_prompts 200` or `set 123 mode '\"mention\"'`",
		Args:  cobra.ExactArgs(3), RunE: func(cmd *cobra.Command, args []string) error {
			patch, err := dotted(args[1], args[2])
			if err != nil {
				return &ExitError{2, err}
			}
			return a.guildCall(func(ctx context.Context, c *client.Client) (client.Guild, error) {
				return c.PatchGuildConfig(ctx, args[0], patch, ifMatch)
			})
		}}
	set.Flags().IntVar(&ifMatch, "if-match", -1, "refuse unless the config version is this")
	cmd.AddCommand(set)
	return cmd
}

// dotted turns "a.b" and a JSON (or bare string) value into {"a": {"b": value}}.
func dotted(key, raw string) (map[string]any, error) {
	if key == "" {
		return nil, errors.New("empty key")
	}
	var value any
	if err := json.Unmarshal([]byte(raw), &value); err != nil {
		value = raw
	}
	parts := strings.Split(key, ".")
	out := map[string]any{}
	cursor := out
	for _, part := range parts[:len(parts)-1] {
		next := map[string]any{}
		cursor[part] = next
		cursor = next
	}
	cursor[parts[len(parts)-1]] = value
	return out, nil
}

func (a *app) guildCall(fn func(context.Context, *client.Client) (client.Guild, error)) error {
	c, err := a.client()
	if err != nil {
		return err
	}
	ctx, cancel := a.ctx()
	defer cancel()
	g, err := fn(ctx, c)
	if err != nil {
		return &ExitError{1, err}
	}
	return a.emit(g, func(w *tabwriter.Writer) {
		fmt.Fprintf(w, "%s\t%s\tstatus %s\tmax tier %s\tversion %d\n", g.ID, g.Label(), g.Status,
			str(g.MaxTier), g.ConfigVersion)
		for _, warning := range g.Warnings {
			fmt.Fprintf(w, "warning\t%s\n", warning)
		}
	})
}

func sessionsCmd(a *app) *cobra.Command {
	cmd := &cobra.Command{Use: "sessions", Aliases: []string{"session"}, Short: "Conversations: list, abort, release"}
	var guild string
	var active bool
	var limit int
	list := &cobra.Command{Use: "list", Short: "List sessions", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			c, err := a.client()
			if err != nil {
				return err
			}
			ctx, cancel := a.ctx()
			defer cancel()
			ss, err := c.Sessions(ctx, guild, active, limit)
			if err != nil {
				return &ExitError{1, err}
			}
			return a.emit(ss, func(w *tabwriter.Writer) {
				fmt.Fprintln(w, "ID\tTIER\tPROFILE\tGUILD\tSTATUS\tWORKER\tLAST\tTITLE")
				for _, s := range ss {
					fmt.Fprintf(w, "%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n", s.ID, s.Tier, s.Profile, str(s.GuildID),
						s.Status, str(s.Worker), when(&s.LastActive), str(s.Title))
				}
			})
		}}
	list.Flags().StringVar(&guild, "guild", "", "only this server")
	list.Flags().BoolVar(&active, "active", false, "only sessions with a live worker")
	list.Flags().IntVar(&limit, "limit", 100, "at most this many")
	cmd.AddCommand(list)
	for _, action := range []string{"abort", "release"} {
		action := action
		cmd.AddCommand(&cobra.Command{Use: action + " <session>", Args: cobra.ExactArgs(1),
			Short: map[string]string{"abort": "Stop the current run", "release": "Close an idle worker"}[action],
			RunE: func(cmd *cobra.Command, args []string) error {
				return a.mapCall(func(ctx context.Context, c *client.Client) (map[string]any, error) {
					return c.SessionAction(ctx, args[0], action)
				})
			}})
	}
	return cmd
}

func (a *app) mapCall(fn func(context.Context, *client.Client) (map[string]any, error)) error {
	c, err := a.client()
	if err != nil {
		return err
	}
	ctx, cancel := a.ctx()
	defer cancel()
	out, err := fn(ctx, c)
	if err != nil {
		return &ExitError{1, err}
	}
	return a.emit(out, func(w *tabwriter.Writer) {
		if id, ok := out["id"]; ok { // a resource came back: its identity and state suffice
			fmt.Fprintf(w, "%v\t%v\n", id, out["status"])
			return
		}
		keys := make([]string, 0, len(out))
		for k := range out {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		for _, k := range keys {
			fmt.Fprintf(w, "%s\t%v\n", k, out[k])
		}
	})
}

func workersCmd(a *app) *cobra.Command {
	return &cobra.Command{Use: "workers", Short: "Live agent workers", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			c, err := a.client()
			if err != nil {
				return err
			}
			ctx, cancel := a.ctx()
			defer cancel()
			ws, err := c.Workers(ctx)
			if err != nil {
				return &ExitError{1, err}
			}
			return a.emit(ws, func(w *tabwriter.Writer) {
				fmt.Fprintln(w, "SESSION\tTIER\tPROFILE\tEXEC\tMODEL\tSTATE\tAGE\tGUILD")
				for _, wk := range ws {
					state := "idle " + strconv.FormatInt(wk.IdleS, 10) + "s"
					if wk.Busy {
						state = "busy"
					}
					fmt.Fprintf(w, "%s\t%s\t%s\t%s\t%s\t%s\t%ds\t%s\n", wk.Session, wk.Tier, wk.Profile,
						wk.ExecMode, wk.Model, state, wk.AgeS, str(wk.GuildID))
				}
			})
		}}
}

func jobsCmd(a *app) *cobra.Command {
	cmd := &cobra.Command{Use: "jobs", Aliases: []string{"job", "schedule"},
		Short: "Scheduled tasks: list, add, pause, resume, run, delete, runs"}
	var guild, status string
	list := &cobra.Command{Use: "list", Short: "List scheduled tasks", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			c, err := a.client()
			if err != nil {
				return err
			}
			ctx, cancel := a.ctx()
			defer cancel()
			js, err := c.Jobs(ctx, guild, status)
			if err != nil {
				return &ExitError{1, err}
			}
			return a.emit(js, func(w *tabwriter.Writer) {
				fmt.Fprintln(w, "ID\tSTATUS\tKIND\tSPEC\tTZ\tNEXT\tGUILD\tNAME")
				for _, j := range js {
					fmt.Fprintf(w, "%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n", j.ID, j.Status, j.Kind, j.Spec, j.TZ,
						when(j.NextRunAt), str(j.GuildID), j.Name)
				}
			})
		}}
	list.Flags().StringVar(&guild, "guild", "", "only this server")
	list.Flags().StringVar(&status, "status", "", "active, paused, done, ...")
	var body client.JobCreate
	var addGuild, name, tz, profile string
	add := &cobra.Command{Use: "add", Short: "Schedule a prompt or reminder", Args: cobra.NoArgs,
		Example: "  lazydcagent jobs add --guild 123 --channel 456 --kind cron --spec '0 9 * * 1-5' --prompt 'Summarize yesterday'",
		RunE: func(cmd *cobra.Command, args []string) error {
			if body.ChannelID == "" || body.Spec == "" || body.Prompt == "" {
				return &ExitError{2, errors.New("--channel, --spec and --prompt are required")}
			}
			for target, value := range map[**string]string{&body.GuildID: addGuild, &body.Name: name,
				&body.TZ: tz, &body.Profile: profile} {
				if value != "" {
					v := value
					*target = &v
				}
			}
			c, err := a.client()
			if err != nil {
				return err
			}
			ctx, cancel := a.ctx()
			defer cancel()
			j, err := c.CreateJob(ctx, body)
			if err != nil {
				return &ExitError{1, err}
			}
			return a.emit(j, func(w *tabwriter.Writer) {
				fmt.Fprintf(w, "%s\t%s\tnext %s\n", j.ID, j.Status, when(j.NextRunAt))
			})
		}}
	add.Flags().StringVar(&addGuild, "guild", "", "server id")
	add.Flags().StringVar(&body.ChannelID, "channel", "", "target channel id")
	add.Flags().StringVar(&body.Kind, "kind", "cron", "cron, interval, once, remind or heartbeat")
	add.Flags().StringVar(&body.Spec, "spec", "", "cron expression, interval (2h), or time (in 2h / ISO)")
	add.Flags().StringVar(&body.Prompt, "prompt", "", "the prompt, or the reminder text")
	add.Flags().StringVar(&name, "name", "", "a short name")
	add.Flags().StringVar(&tz, "tz", "", "IANA time zone")
	add.Flags().StringVar(&profile, "profile", "", "profile for model runs")
	cmd.AddCommand(list, add)
	for _, action := range []string{"pause", "resume", "run"} {
		action := action
		cmd.AddCommand(&cobra.Command{Use: action + " <job>", Args: cobra.ExactArgs(1),
			Short: strings.ToUpper(action[:1]) + action[1:] + " a scheduled task",
			RunE: func(cmd *cobra.Command, args []string) error {
				return a.mapCall(func(ctx context.Context, c *client.Client) (map[string]any, error) {
					return c.JobAction(ctx, args[0], action)
				})
			}})
	}
	cmd.AddCommand(&cobra.Command{Use: "delete <job>", Short: "Delete a scheduled task", Args: cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			c, err := a.client()
			if err != nil {
				return err
			}
			ctx, cancel := a.ctx()
			defer cancel()
			if err := c.DeleteJob(ctx, args[0]); err != nil {
				return &ExitError{1, err}
			}
			return a.emit(map[string]string{"deleted": args[0]}, func(w *tabwriter.Writer) {
				fmt.Fprintf(w, "deleted\t%s\n", args[0])
			})
		}})
	cmd.AddCommand(&cobra.Command{Use: "runs <job>", Short: "Recent runs", Args: cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			c, err := a.client()
			if err != nil {
				return err
			}
			ctx, cancel := a.ctx()
			defer cancel()
			rs, err := c.JobRuns(ctx, args[0], 20)
			if err != nil {
				return &ExitError{1, err}
			}
			return a.emit(rs, func(w *tabwriter.Writer) {
				fmt.Fprintln(w, "SCHEDULED\tOUTCOME\tSESSION\tERROR")
				for _, r := range rs {
					fmt.Fprintf(w, "%s\t%s\t%s\t%s\n", when(&r.ScheduledFor), str(r.Outcome), str(r.SessionID), str(r.Error))
				}
			})
		}})
	return cmd
}

func draftsCmd(a *app) *cobra.Command {
	cmd := &cobra.Command{Use: "drafts", Short: "Posts waiting for confirmation"}
	var status string
	list := &cobra.Command{Use: "list", Short: "List drafts", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			c, err := a.client()
			if err != nil {
				return err
			}
			ctx, cancel := a.ctx()
			defer cancel()
			ds, err := c.Drafts(ctx, status, "")
			if err != nil {
				return &ExitError{1, err}
			}
			return a.emit(ds, func(w *tabwriter.Writer) {
				fmt.Fprintln(w, "ID\tSTATUS\tTIER\tTARGET\tTITLE")
				for _, d := range ds {
					fmt.Fprintf(w, "%s\t%s\t%s\t%s\t%s\n", d.ID, d.Status, d.Tier, d.TargetChannel, d.Title)
				}
			})
		}}
	list.Flags().StringVar(&status, "status", "pending", "pending, sent, cancelled, failed")
	reject := &cobra.Command{Use: "reject <draft>", Short: "Cancel a pending draft", Args: cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			c, err := a.client()
			if err != nil {
				return err
			}
			ctx, cancel := a.ctx()
			defer cancel()
			d, err := c.RejectDraft(ctx, args[0])
			if err != nil {
				return &ExitError{1, err}
			}
			return a.emit(d, func(w *tabwriter.Writer) { fmt.Fprintf(w, "%s\t%s\n", d.ID, d.Status) })
		}}
	cmd.AddCommand(list, reject)
	return cmd
}

func memoryCmd(a *app) *cobra.Command {
	cmd := &cobra.Command{Use: "memory", Short: "Saved notes: list, rm"}
	var guild, channel, query string
	list := &cobra.Command{Use: "list", Short: "List notes", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			c, err := a.client()
			if err != nil {
				return err
			}
			ctx, cancel := a.ctx()
			defer cancel()
			ns, err := c.Memory(ctx, guild, channel, query, 200)
			if err != nil {
				return &ExitError{1, err}
			}
			return a.emit(ns, func(w *tabwriter.Writer) {
				fmt.Fprintln(w, "ID\tTIER\tSCOPE\tGUILD\tKIND\tTEXT")
				for _, n := range ns {
					fmt.Fprintf(w, "%s\t%s\t%s\t%s\t%s\t%s\n", n.ID, n.Tier, n.Scope, str(n.Guild), n.Kind, n.Text)
				}
			})
		}}
	list.Flags().StringVar(&guild, "guild", "", "only this server")
	list.Flags().StringVar(&channel, "channel", "", "only this channel")
	list.Flags().StringVarP(&query, "query", "q", "", "words that must appear")
	var rmGuild string
	rm := &cobra.Command{Use: "rm <note>", Short: "Remove a note", Args: cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			c, err := a.client()
			if err != nil {
				return err
			}
			ctx, cancel := a.ctx()
			defer cancel()
			if err := c.DeleteMemory(ctx, args[0], rmGuild); err != nil {
				return &ExitError{1, err}
			}
			return a.emit(map[string]string{"removed": args[0]}, func(w *tabwriter.Writer) {
				fmt.Fprintf(w, "removed\t%s\n", args[0])
			})
		}}
	rm.Flags().StringVar(&rmGuild, "guild", "", "the note's server")
	cmd.AddCommand(list, rm)
	return cmd
}

func usageCmd(a *app) *cobra.Command {
	var guild, by string
	var days int
	cmd := &cobra.Command{Use: "usage", Short: "Token and cost totals", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			c, err := a.client()
			if err != nil {
				return err
			}
			ctx, cancel := a.ctx()
			defer cancel()
			rows, err := c.Usage(ctx, time.Now().AddDate(0, 0, -days), guild, by)
			if err != nil {
				return &ExitError{1, err}
			}
			return a.emit(rows, func(w *tabwriter.Writer) {
				fmt.Fprintf(w, "%s\tCALLS\tSESSIONS\tINPUT\tOUTPUT\tCOST\n", strings.ToUpper(by))
				for _, r := range rows {
					cost := 0.0
					if r.Cost != nil {
						cost = *r.Cost
					}
					fmt.Fprintf(w, "%s\t%d\t%d\t%d\t%d\t$%.4f\n", str(r.Key), r.Calls, r.Sessions,
						deref(r.Input), deref(r.Output), cost)
				}
			})
		}}
	cmd.Flags().StringVar(&guild, "guild", "", "only this server")
	cmd.Flags().StringVar(&by, "by", "guild", "guild, user, model, day or tier")
	cmd.Flags().IntVar(&days, "days", 7, "look back this many days")
	return cmd
}

func deref(p *int64) int64 {
	if p == nil {
		return 0
	}
	return *p
}

func auditCmd(a *app) *cobra.Command {
	var guild string
	var limit int
	cmd := &cobra.Command{Use: "audit", Short: "Administrative changes", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			c, err := a.client()
			if err != nil {
				return err
			}
			ctx, cancel := a.ctx()
			defer cancel()
			es, err := c.Audit(ctx, guild, limit)
			if err != nil {
				return &ExitError{1, err}
			}
			return a.emit(es, func(w *tabwriter.Writer) {
				fmt.Fprintln(w, "TIME\tACTOR\tACTION\tGUILD\tTARGET")
				for _, e := range es {
					fmt.Fprintf(w, "%s\t%s\t%s\t%s\t%s\n", when(&e.TS), e.Actor, e.Action, str(e.GuildID), str(e.Target))
				}
			})
		}}
	cmd.Flags().StringVar(&guild, "guild", "", "only this server")
	cmd.Flags().IntVar(&limit, "limit", 50, "at most this many")
	return cmd
}

func modelsCmd(a *app) *cobra.Command {
	cmd := &cobra.Command{Use: "models", Short: "Models per tier and profile: show, set, reset"}
	show := func(m client.Models) error {
		return a.emit(m, func(w *tabwriter.Writer) {
			fmt.Fprintln(w, "TIER\tPROFILE\tMODEL\tTHINKING\tOVERRIDE")
			for _, r := range m.Models {
				over := ""
				if r.Overridden != nil && *r.Overridden {
					over = "*"
				}
				fmt.Fprintf(w, "%s\t%s\t%s\t%s\t%s\n", r.Tier, r.Profile, str(r.Model), str(r.Thinking), over)
			}
		})
	}
	call := func(fn func(context.Context, *client.Client) (client.Models, error)) error {
		c, err := a.client()
		if err != nil {
			return err
		}
		ctx, cancel := a.ctx()
		defer cancel()
		m, err := fn(ctx, c)
		if err != nil {
			return &ExitError{1, err}
		}
		return show(m)
	}
	cmd.AddCommand(&cobra.Command{Use: "show", Short: "Show models", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			return call(func(ctx context.Context, c *client.Client) (client.Models, error) { return c.Models(ctx) })
		}})
	var thinking string
	set := &cobra.Command{Use: "set <tier> <profile> <provider/model>", Short: "Override a model", Args: cobra.ExactArgs(3),
		RunE: func(cmd *cobra.Command, args []string) error {
			return call(func(ctx context.Context, c *client.Client) (client.Models, error) {
				return c.SetModel(ctx, args[0], args[1], args[2], thinking)
			})
		}}
	set.Flags().StringVar(&thinking, "thinking", "", "off, minimal, low, medium, high, xhigh, max")
	cmd.AddCommand(set, &cobra.Command{Use: "reset <tier> <profile>", Short: "Remove an override", Args: cobra.ExactArgs(2),
		RunE: func(cmd *cobra.Command, args []string) error {
			return call(func(ctx context.Context, c *client.Client) (client.Models, error) {
				return c.ClearModel(ctx, args[0], args[1])
			})
		}})
	return cmd
}

func policyCmd(a *app) *cobra.Command {
	cmd := &cobra.Command{Use: "policy", Short: "Owner policy: show, validate, reload"}
	cmd.AddCommand(&cobra.Command{Use: "show", Short: "The loaded policy.yaml", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			c, err := a.client()
			if err != nil {
				return err
			}
			ctx, cancel := a.ctx()
			defer cancel()
			var out map[string]any
			if err := c.Raw(ctx, "/v1/policy", &out); err != nil {
				return &ExitError{1, err}
			}
			a.json = true
			return a.emit(out, nil)
		}})
	cmd.AddCommand(&cobra.Command{Use: "validate <file>", Short: "Validate a policy file", Args: cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			text, err := os.ReadFile(args[0])
			if err != nil {
				return &ExitError{2, err}
			}
			c, err := a.client()
			if err != nil {
				return err
			}
			ctx, cancel := a.ctx()
			defer cancel()
			out, err := c.PolicyValidate(ctx, string(text))
			if err != nil {
				return &ExitError{1, err}
			}
			if ok, _ := out["ok"].(bool); !ok {
				fmt.Fprintln(a.errOut, out["error"])
				return &ExitError{1, errors.New("invalid policy")}
			}
			return a.emit(out, func(w *tabwriter.Writer) { fmt.Fprintln(w, "ok") })
		}})
	cmd.AddCommand(&cobra.Command{Use: "reload", Short: "Reload policy.yaml now", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			return a.mapCall(func(ctx context.Context, c *client.Client) (map[string]any, error) {
				return c.PolicyReload(ctx)
			})
		}})
	return cmd
}

func eventsCmd(a *app) *cobra.Command {
	var topics []string
	var after int64
	cmd := &cobra.Command{Use: "events", Short: "Follow the daemon's event stream", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			c, err := a.client()
			if err != nil {
				return err
			}
			enc := json.NewEncoder(a.out)
			err = c.Events(cmd.Context(), topics, after, func(e client.Event) {
				if a.json {
					_ = enc.Encode(e)
					return
				}
				fmt.Fprintf(a.out, "%6d %-8s %-10s %s %v\n", e.Seq, e.Topic, e.Type, str(e.GuildID), e.Data)
			})
			if err != nil && !errors.Is(err, context.Canceled) {
				return &ExitError{1, err}
			}
			return nil
		}}
	cmd.Flags().StringSliceVar(&topics, "topics", nil, "workers, sessions, jobs, audit, usage, policy, guilds, drafts")
	cmd.Flags().Int64Var(&after, "after", 0, "replay events after this sequence number")
	return cmd
}

func upgradeCmd(a *app) *cobra.Command {
	var check bool
	cmd := &cobra.Command{Use: "upgrade", Short: "How to upgrade lazydcagent", Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			path := "github.com/daviddwlee84/discord-agent/lazy/cmd/lazydcagent"
			fmt.Fprintf(a.out, "installed: %s\n", version())
			if check {
				fmt.Fprintf(a.out, "latest: go list -m -versions github.com/daviddwlee84/discord-agent/lazy\n")
				return nil
			}
			fmt.Fprintf(a.out, "upgrade with: go install %s@latest\n(the daemon is upgraded separately; see the docs)\n", path)
			return nil
		}}
	cmd.Flags().BoolVar(&check, "check", false, "only report the installed version")
	return cmd
}
