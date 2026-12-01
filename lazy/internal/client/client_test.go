package client

import (
	"context"
	"encoding/json"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func serve(t *testing.T, handler http.HandlerFunc) *Client {
	t.Helper()
	dir, err := os.MkdirTemp("/tmp", "lazyd")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	socket := filepath.Join(dir, "admin.sock")
	listener, err := net.Listen("unix", socket)
	if err != nil {
		t.Fatal(err)
	}
	server := &http.Server{Handler: handler}
	go server.Serve(listener)
	t.Cleanup(func() { server.Close() })
	c, err := New(Config{Socket: socket, Token: "tok"})
	if err != nil {
		t.Fatal(err)
	}
	return c
}

func TestClientSendsTokenAndDecodes(t *testing.T) {
	c := serve(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer tok" {
			w.WriteHeader(401)
			return
		}
		switch r.URL.Path {
		case "/v1/guilds":
			if r.URL.Query().Get("status") != "pending" {
				t.Errorf("status filter not sent: %s", r.URL.RawQuery)
			}
			w.Write([]byte(`[{"id":"1","name":"One","status":"pending","managed":"runtime","config_version":1,"extra":true}]`))
		case "/v1/guilds/1/config":
			if r.Method != "PATCH" || r.Header.Get("If-Match") != "3" {
				t.Errorf("patch: %s %q", r.Method, r.Header.Get("If-Match"))
			}
			w.Header().Set("Content-Type", "application/problem+json")
			w.WriteHeader(412)
			w.Write([]byte(`{"title":"conflict","status":412,"code":"conflict","detail":"reload"}`))
		}
	})
	guilds, err := c.Guilds(context.Background(), "pending")
	if err != nil || len(guilds) != 1 || guilds[0].Label() != "One" {
		t.Fatalf("guilds: %v %+v", err, guilds)
	}
	_, err = c.PatchGuildConfig(context.Background(), "1", map[string]any{"mode": "mention"}, 3)
	if !IsProblem(err, "conflict") || !strings.Contains(err.Error(), "reload") {
		t.Fatalf("want conflict problem, got %v", err)
	}
}

func TestReadSSE(t *testing.T) {
	stream := ": connected\n\nid: 7\nevent: jobs\ndata: {\"seq\":7,\"topic\":\"jobs\",\"type\":\"run\",\"data\":{\"job\":\"j1\"}}\n\n: ping\n\n"
	var got []Event
	if err := ReadSSE(strings.NewReader(stream), func(e Event) { got = append(got, e) }); err != nil {
		t.Fatal(err)
	}
	if len(got) != 1 || got[0].Seq != 7 || got[0].Data["job"] != "j1" {
		t.Fatalf("events: %+v", got)
	}
}

// Every JSON field the client decodes must exist in the admin API's schema, so a renamed
// field breaks this test instead of silently reading zero values.
func TestTypesMatchTheOpenAPIDocument(t *testing.T) {
	raw, err := os.ReadFile("../../../api/openapi.v1.json")
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Components struct {
			Schemas map[string]struct {
				Properties map[string]any `json:"properties"`
			} `json:"schemas"`
		} `json:"components"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	cases := map[string]any{"Status": Status{}, "Guild": Guild{}, "GuildEffective": GuildEffective{},
		"Channel": Channel{}, "Session": Session{}, "Worker": Worker{}, "Job": Job{}, "JobRun": JobRun{},
		"Draft": Draft{}, "Note": Note{}, "UsageRow": UsageRow{}, "AuditEntry": AuditEntry{},
		"ModelRow": ModelRow{}, "Models": Models{}, "Event": Event{}, "Problem": Problem{},
		"JobCreate": JobCreate{}}
	for schema, value := range cases {
		props := doc.Components.Schemas[schema].Properties
		if props == nil {
			t.Errorf("schema %s missing from the document", schema)
			continue
		}
		typ := reflect.TypeOf(value)
		for i := 0; i < typ.NumField(); i++ {
			name := strings.Split(typ.Field(i).Tag.Get("json"), ",")[0]
			if _, ok := props[name]; !ok {
				t.Errorf("%s.%s: field %q is not in the API schema", schema, typ.Field(i).Name, name)
			}
		}
	}
}
