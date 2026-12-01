// Package client talks to the discord-agent admin API (api/openapi.v1.json).
//
// Responses may carry fields this client does not know; they are ignored, so a newer
// daemon keeps working with an older lazydcagent within /v1.
package client

// Status is GET /v1/status.
type Status struct {
	Name     string         `json:"name"`
	Build    string         `json:"build"`
	UptimeS  int64          `json:"uptime_s"`
	Discord  DiscordStatus  `json:"discord"`
	Workers  WorkerCounts   `json:"workers"`
	Guilds   map[string]int `json:"guilds"`
	Jobs     map[string]int `json:"jobs"`
	Tiers    []string       `json:"tiers"`
	Profiles []string       `json:"profiles"`
	Backend  string         `json:"backend"`
	Schema   int            `json:"schema"`
}

type DiscordStatus struct {
	Connected bool     `json:"connected"`
	LatencyMs *float64 `json:"latency_ms"`
}

type WorkerCounts struct {
	Live int `json:"live"`
	Busy int `json:"busy"`
	Max  int `json:"max"`
}

// Guild is one server the bot knows.
type Guild struct {
	ID            string         `json:"id"`
	Name          *string        `json:"name"`
	Status        string         `json:"status"`
	MaxTier       *string        `json:"max_tier"`
	Managed       string         `json:"managed"`
	ConfigVersion int            `json:"config_version"`
	Overlay       map[string]any `json:"overlay"`
	JoinedAt      *float64       `json:"joined_at"`
	RegisteredBy  *string        `json:"registered_by"`
	Warnings      []string       `json:"warnings"`
}

func (g Guild) Label() string {
	if g.Name != nil && *g.Name != "" {
		return *g.Name
	}
	return g.ID
}

type GuildEffective struct {
	ID       string         `json:"id"`
	Status   string         `json:"status"`
	Config   map[string]any `json:"config"`
	Warnings []string       `json:"warnings"`
}

type Channel struct {
	ID              string  `json:"id"`
	Name            string  `json:"name"`
	Category        *string `json:"category"`
	EveryoneCanRead bool    `json:"everyone_can_read"`
	Tier            *string `json:"tier"`
	Mode            string  `json:"mode"`
}

type Session struct {
	ID         string  `json:"id"`
	Tier       string  `json:"tier"`
	Profile    string  `json:"profile"`
	Surface    string  `json:"surface"`
	GuildID    *string `json:"guild_id"`
	ChannelID  *string `json:"channel_id"`
	ThreadID   *string `json:"thread_id"`
	CreatedBy  *string `json:"created_by"`
	Title      *string `json:"title"`
	CreatedAt  float64 `json:"created_at"`
	LastActive float64 `json:"last_active"`
	Status     string  `json:"status"`
	Workspace  *string `json:"workspace"`
	ForkedFrom *string `json:"forked_from"`
	Worker     *string `json:"worker"`
}

type Worker struct {
	Session  string  `json:"session"`
	Tier     string  `json:"tier"`
	Profile  string  `json:"profile"`
	ExecMode string  `json:"exec_mode"`
	Model    string  `json:"model"`
	Thinking string  `json:"thinking"`
	Busy     bool    `json:"busy"`
	Dead     bool    `json:"dead"`
	AgeS     int64   `json:"age_s"`
	IdleS    int64   `json:"idle_s"`
	GuildID  *string `json:"guild_id"`
	Title    *string `json:"title"`
}

type Job struct {
	ID         string   `json:"id"`
	Name       string   `json:"name"`
	GuildID    *string  `json:"guild_id"`
	ChannelID  string   `json:"channel_id"`
	Delivery   string   `json:"delivery"`
	Kind       string   `json:"kind"`
	Spec       string   `json:"spec"`
	TZ         string   `json:"tz"`
	Prompt     string   `json:"prompt"`
	Profile    *string  `json:"profile"`
	Tier       string   `json:"tier"`
	Status     string   `json:"status"`
	NextRunAt  *float64 `json:"next_run_at"`
	LastRunAt  *float64 `json:"last_run_at"`
	Misfire    string   `json:"misfire"`
	Failures   int      `json:"failures"`
	CreatedBy  string   `json:"created_by"`
	CreatedVia string   `json:"created_via"`
}

type JobRun struct {
	ID           string   `json:"id"`
	JobID        string   `json:"job_id"`
	ScheduledFor float64  `json:"scheduled_for"`
	StartedAt    *float64 `json:"started_at"`
	FinishedAt   *float64 `json:"finished_at"`
	Outcome      *string  `json:"outcome"`
	SessionID    *string  `json:"session_id"`
	MessageID    *string  `json:"message_id"`
	Error        *string  `json:"error"`
}

type JobCreate struct {
	GuildID   *string `json:"guild_id,omitempty"`
	ChannelID string  `json:"channel_id"`
	Kind      string  `json:"kind"`
	Spec      string  `json:"spec"`
	Prompt    string  `json:"prompt"`
	Name      *string `json:"name,omitempty"`
	TZ        *string `json:"tz,omitempty"`
	Profile   *string `json:"profile,omitempty"`
}

type Draft struct {
	ID            string  `json:"id"`
	Status        string  `json:"status"`
	Tier          string  `json:"tier"`
	Requester     string  `json:"requester"`
	TargetChannel string  `json:"target_channel"`
	TargetGuild   *string `json:"target_guild"`
	Mode          string  `json:"mode"`
	Title         string  `json:"title"`
	Body          string  `json:"body"`
	CreatedAt     float64 `json:"created_at"`
}

type Note struct {
	ID        string  `json:"id"`
	Tier      string  `json:"tier"`
	Scope     string  `json:"scope"`
	Guild     *string `json:"guild"`
	Channel   *string `json:"channel"`
	Kind      string  `json:"kind"`
	Text      string  `json:"text"`
	Status    string  `json:"status"`
	Via       string  `json:"via"`
	CreatedAt string  `json:"created_at"`
}

type UsageRow struct {
	Key       *string  `json:"key"`
	Calls     int      `json:"calls"`
	Sessions  int      `json:"sessions"`
	Input     *int64   `json:"input"`
	Output    *int64   `json:"output"`
	CacheRead *int64   `json:"cache_read"`
	Cost      *float64 `json:"cost"`
}

type AuditEntry struct {
	ID      int64   `json:"id"`
	TS      float64 `json:"ts"`
	Actor   string  `json:"actor"`
	Action  string  `json:"action"`
	GuildID *string `json:"guild_id"`
	Target  *string `json:"target"`
	Detail  any     `json:"detail"`
}

type ModelRow struct {
	Tier        string  `json:"tier"`
	Profile     string  `json:"profile"`
	Model       *string `json:"model"`
	Thinking    *string `json:"thinking"`
	Overridden  *bool   `json:"overridden"`
	ExecDiscord *string `json:"exec_discord"`
	Error       *string `json:"error"`
}

type Models struct {
	Models    []ModelRow          `json:"models"`
	Overrides []map[string]any    `json:"overrides"`
	Allowed   map[string][]string `json:"allowed"`
}

// Event is one Server-Sent Event of GET /v1/events.
type Event struct {
	Seq     int64          `json:"seq"`
	Topic   string         `json:"topic"`
	Type    string         `json:"type"`
	GuildID *string        `json:"guild_id"`
	Data    map[string]any `json:"data"`
}

// Problem is an RFC 9457 error document.
type Problem struct {
	Title  string `json:"title"`
	Status int    `json:"status"`
	Code   string `json:"code"`
	Detail string `json:"detail"`
}

func (p *Problem) Error() string {
	if p.Detail != "" {
		return p.Code + ": " + p.Detail
	}
	return p.Code
}
