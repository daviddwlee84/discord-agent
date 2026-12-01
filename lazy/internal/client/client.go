package client

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// Config says where the daemon is and how to authenticate.
type Config struct {
	Socket    string // Unix socket (default $DAGENT_HOME/run/admin.sock)
	Addr      string // host:port instead of the socket
	TokenFile string // default $DAGENT_HOME/secrets/admin_token
	Token     string // wins over TokenFile
	Timeout   time.Duration
}

// Home is the discord-agent instance directory, as the daemon resolves it.
func Home() string {
	if h := os.Getenv("DAGENT_HOME"); h != "" {
		return h
	}
	state := os.Getenv("XDG_STATE_HOME")
	if state == "" {
		home, _ := os.UserHomeDir()
		state = filepath.Join(home, ".local", "state")
	}
	return filepath.Join(state, "discord-agent")
}

// Defaults fills unset fields from LAZYDCAGENT_* variables and the instance directory.
func (c Config) Defaults() Config {
	if c.Socket == "" {
		c.Socket = firstNonEmpty(os.Getenv("LAZYDCAGENT_SOCKET"), os.Getenv("DAGENT_ADMIN_SOCKET"),
			filepath.Join(Home(), "run", "admin.sock"))
	}
	if c.Addr == "" {
		c.Addr = os.Getenv("LAZYDCAGENT_ADDR")
	}
	if c.Token == "" {
		c.Token = os.Getenv("LAZYDCAGENT_TOKEN")
	}
	if c.TokenFile == "" {
		c.TokenFile = firstNonEmpty(os.Getenv("LAZYDCAGENT_TOKEN_FILE"),
			filepath.Join(Home(), "secrets", "admin_token"))
	}
	if c.Timeout == 0 {
		c.Timeout = 30 * time.Second
	}
	return c
}

func firstNonEmpty(values ...string) string {
	for _, v := range values {
		if v != "" {
			return v
		}
	}
	return ""
}

// Client is a typed admin API client.
type Client struct {
	cfg    Config
	http   *http.Client
	stream *http.Client
	base   string
	token  string
}

// New builds a client; it does not contact the daemon.
func New(cfg Config) (*Client, error) {
	cfg = cfg.Defaults()
	token := cfg.Token
	if token == "" {
		raw, err := os.ReadFile(cfg.TokenFile)
		if err != nil {
			return nil, fmt.Errorf("admin token: %w (run `discord-agent setup`, or pass --token-file)", err)
		}
		token = strings.TrimSpace(string(raw))
	}
	transport := &http.Transport{}
	base := "http://" + cfg.Addr
	if cfg.Addr == "" {
		socket := cfg.Socket
		transport.DialContext = func(ctx context.Context, _, _ string) (net.Conn, error) {
			var d net.Dialer
			return d.DialContext(ctx, "unix", socket)
		}
		base = "http://localhost"
	}
	return &Client{cfg: cfg, base: base, token: token,
		http:   &http.Client{Transport: transport, Timeout: cfg.Timeout},
		stream: &http.Client{Transport: transport}}, nil
}

// Target describes where the client connects (for status lines).
func (c *Client) Target() string {
	if c.cfg.Addr != "" {
		return c.cfg.Addr
	}
	return c.cfg.Socket
}

func (c *Client) do(ctx context.Context, method, path string, query url.Values, body any,
	headers map[string]string, out any) error {
	var reader io.Reader
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			return err
		}
		reader = bytes.NewReader(raw)
	}
	target := c.base + path
	if len(query) > 0 {
		target += "?" + query.Encode()
	}
	req, err := http.NewRequestWithContext(ctx, method, target, reader)
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+c.token)
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return fmt.Errorf("cannot reach the daemon at %s: %w", c.Target(), err)
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		return err
	}
	if resp.StatusCode >= 300 {
		problem := &Problem{Status: resp.StatusCode, Code: strings.ToLower(http.StatusText(resp.StatusCode))}
		_ = json.Unmarshal(raw, problem)
		return problem
	}
	if out == nil {
		return nil
	}
	return json.Unmarshal(raw, out)
}

// IsProblem reports whether err is an API problem with the given code.
func IsProblem(err error, code string) bool {
	var p *Problem
	return errors.As(err, &p) && p.Code == code
}

func q(pairs ...string) url.Values {
	v := url.Values{}
	for i := 0; i+1 < len(pairs); i += 2 {
		if pairs[i+1] != "" {
			v.Set(pairs[i], pairs[i+1])
		}
	}
	return v
}

func (c *Client) Status(ctx context.Context) (Status, error) {
	var s Status
	return s, c.do(ctx, "GET", "/v1/status", nil, nil, nil, &s)
}

func (c *Client) Guilds(ctx context.Context, status string) ([]Guild, error) {
	var g []Guild
	return g, c.do(ctx, "GET", "/v1/guilds", q("status", status), nil, nil, &g)
}

func (c *Client) Guild(ctx context.Context, id string) (Guild, error) {
	var g Guild
	return g, c.do(ctx, "GET", "/v1/guilds/"+url.PathEscape(id), nil, nil, nil, &g)
}

func (c *Client) GuildEffective(ctx context.Context, id string) (GuildEffective, error) {
	var g GuildEffective
	return g, c.do(ctx, "GET", "/v1/guilds/"+url.PathEscape(id)+"/effective", nil, nil, nil, &g)
}

func (c *Client) GuildChannels(ctx context.Context, id string) ([]Channel, error) {
	var ch []Channel
	return ch, c.do(ctx, "GET", "/v1/guilds/"+url.PathEscape(id)+"/channels", nil, nil, nil, &ch)
}

func (c *Client) RegisterGuild(ctx context.Context, id, maxTier string) (Guild, error) {
	body := map[string]any{}
	if maxTier != "" {
		body["max_tier"] = maxTier
	}
	var g Guild
	return g, c.do(ctx, "POST", "/v1/guilds/"+url.PathEscape(id)+"/register", nil, body, nil, &g)
}

// GuildAction is block, unblock or leave.
func (c *Client) GuildAction(ctx context.Context, id, action string) (Guild, error) {
	var g Guild
	return g, c.do(ctx, "POST", "/v1/guilds/"+url.PathEscape(id)+"/"+action, nil, nil, nil, &g)
}

// PatchGuildConfig merges patch into the server's runtime config; ifMatch < 0 skips the check.
func (c *Client) PatchGuildConfig(ctx context.Context, id string, patch map[string]any, ifMatch int) (Guild, error) {
	headers := map[string]string{}
	if ifMatch >= 0 {
		headers["If-Match"] = strconv.Itoa(ifMatch)
	}
	var g Guild
	return g, c.do(ctx, "PATCH", "/v1/guilds/"+url.PathEscape(id)+"/config", nil, patch, headers, &g)
}

func (c *Client) Sessions(ctx context.Context, guild string, active bool, limit int) ([]Session, error) {
	values := q("guild", guild, "limit", strconv.Itoa(limit))
	if active {
		values.Set("active", "true")
	}
	var s []Session
	return s, c.do(ctx, "GET", "/v1/sessions", values, nil, nil, &s)
}

// SessionAction is abort or release.
func (c *Client) SessionAction(ctx context.Context, id, action string) (map[string]any, error) {
	var out map[string]any
	return out, c.do(ctx, "POST", "/v1/sessions/"+url.PathEscape(id)+"/"+action, nil, nil, nil, &out)
}

func (c *Client) Workers(ctx context.Context) ([]Worker, error) {
	var w []Worker
	return w, c.do(ctx, "GET", "/v1/workers", nil, nil, nil, &w)
}

func (c *Client) Jobs(ctx context.Context, guild, status string) ([]Job, error) {
	var j []Job
	return j, c.do(ctx, "GET", "/v1/jobs", q("guild", guild, "status", status), nil, nil, &j)
}

func (c *Client) CreateJob(ctx context.Context, body JobCreate) (Job, error) {
	var j Job
	return j, c.do(ctx, "POST", "/v1/jobs", nil, body, nil, &j)
}

// JobAction is pause, resume or run.
func (c *Client) JobAction(ctx context.Context, id, action string) (map[string]any, error) {
	var out map[string]any
	return out, c.do(ctx, "POST", "/v1/jobs/"+url.PathEscape(id)+"/"+action, nil, nil, nil, &out)
}

func (c *Client) DeleteJob(ctx context.Context, id string) error {
	return c.do(ctx, "DELETE", "/v1/jobs/"+url.PathEscape(id), nil, nil, nil, nil)
}

func (c *Client) JobRuns(ctx context.Context, id string, limit int) ([]JobRun, error) {
	var r []JobRun
	return r, c.do(ctx, "GET", "/v1/jobs/"+url.PathEscape(id)+"/runs", q("limit", strconv.Itoa(limit)), nil, nil, &r)
}

func (c *Client) Drafts(ctx context.Context, status, guild string) ([]Draft, error) {
	var d []Draft
	return d, c.do(ctx, "GET", "/v1/drafts", q("status", status, "guild", guild), nil, nil, &d)
}

func (c *Client) RejectDraft(ctx context.Context, id string) (Draft, error) {
	var d Draft
	return d, c.do(ctx, "POST", "/v1/drafts/"+url.PathEscape(id)+"/reject", nil, nil, nil, &d)
}

func (c *Client) Memory(ctx context.Context, guild, channel, query string, limit int) ([]Note, error) {
	var n []Note
	return n, c.do(ctx, "GET", "/v1/memory", q("guild", guild, "channel", channel, "q", query,
		"limit", strconv.Itoa(limit)), nil, nil, &n)
}

func (c *Client) DeleteMemory(ctx context.Context, id, guild string) error {
	return c.do(ctx, "DELETE", "/v1/memory/"+url.PathEscape(id), q("guild", guild), nil, nil, nil)
}

func (c *Client) Usage(ctx context.Context, since time.Time, guild, groupBy string) ([]UsageRow, error) {
	var u []UsageRow
	return u, c.do(ctx, "GET", "/v1/usage", q("since", strconv.FormatInt(since.Unix(), 10),
		"guild", guild, "group_by", groupBy), nil, nil, &u)
}

func (c *Client) Audit(ctx context.Context, guild string, limit int) ([]AuditEntry, error) {
	var a []AuditEntry
	return a, c.do(ctx, "GET", "/v1/audit", q("guild", guild, "limit", strconv.Itoa(limit)), nil, nil, &a)
}

func (c *Client) Models(ctx context.Context) (Models, error) {
	var m Models
	return m, c.do(ctx, "GET", "/v1/models", nil, nil, nil, &m)
}

func (c *Client) SetModel(ctx context.Context, tier, profile, model, thinking string) (Models, error) {
	body := map[string]any{"model": model}
	if thinking != "" {
		body["thinking"] = thinking
	}
	var m Models
	return m, c.do(ctx, "PUT", "/v1/models/"+tier+"/"+profile, nil, body, nil, &m)
}

func (c *Client) ClearModel(ctx context.Context, tier, profile string) (Models, error) {
	var m Models
	return m, c.do(ctx, "DELETE", "/v1/models/"+tier+"/"+profile, nil, nil, nil, &m)
}

func (c *Client) PolicyReload(ctx context.Context) (map[string]any, error) {
	var out map[string]any
	return out, c.do(ctx, "POST", "/v1/policy/reload", nil, nil, nil, &out)
}

func (c *Client) PolicyValidate(ctx context.Context, text string) (map[string]any, error) {
	var out map[string]any
	return out, c.do(ctx, "POST", "/v1/policy/validate", nil, map[string]string{"text": text}, nil, &out)
}

func (c *Client) Raw(ctx context.Context, path string, out any) error {
	return c.do(ctx, "GET", path, nil, nil, nil, out)
}

// Events streams GET /v1/events until ctx ends; after resumes from a sequence number.
func (c *Client) Events(ctx context.Context, topics []string, after int64, fn func(Event)) error {
	values := q("topics", strings.Join(topics, ","))
	req, err := http.NewRequestWithContext(ctx, "GET", c.base+"/v1/events?"+values.Encode(), nil)
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+c.token)
	req.Header.Set("Accept", "text/event-stream")
	if after > 0 {
		req.Header.Set("Last-Event-ID", strconv.FormatInt(after, 10))
	}
	resp, err := c.stream.Do(req)
	if err != nil {
		return fmt.Errorf("cannot reach the daemon at %s: %w", c.Target(), err)
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 300 {
		return &Problem{Status: resp.StatusCode, Code: strings.ToLower(http.StatusText(resp.StatusCode))}
	}
	return ReadSSE(resp.Body, fn)
}

// ReadSSE decodes a text/event-stream body into events (comments are pings).
func ReadSSE(r io.Reader, fn func(Event)) error {
	scanner := bufio.NewScanner(r)
	scanner.Buffer(make([]byte, 64*1024), 4*1024*1024)
	var data strings.Builder
	for scanner.Scan() {
		line := scanner.Text()
		switch {
		case line == "":
			if data.Len() > 0 {
				var ev Event
				if err := json.Unmarshal([]byte(data.String()), &ev); err == nil {
					fn(ev)
				}
				data.Reset()
			}
		case strings.HasPrefix(line, "data:"):
			data.WriteString(strings.TrimSpace(strings.TrimPrefix(line, "data:")))
		}
	}
	return scanner.Err()
}
